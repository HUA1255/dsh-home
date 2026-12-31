"""托管入口仅在本地私有目录写入服务端生成的文件名。"""

import hashlib
import os
import re
import shutil
from contextlib import contextmanager
from pathlib import Path

from fastapi.concurrency import run_in_threadpool


class Rejected(Exception):
    def __init__(self, status=403, code="FORBIDDEN"):
        self.status = status
        self.code = code


class InboxFiles:
    def __init__(self, database: Path):
        database = database.resolve()
        self.path = database.with_name(database.name + ".inbox")

    @contextmanager
    def directory(self):
        self.path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError
            yield fd
        finally:
            os.close(fd)

    def ensure_capacity(self, db, extra=0):
        # 同一写事务中计入尚在流式写入的整份文件。给数据库和文件系统留余量。
        pending = db.execute("""SELECT coalesce(sum(size), 0) FROM home_inbox_plans
            WHERE file_id IS NOT NULL AND ready=0""").fetchone()[0]
        with self.directory() as directory:
            if shutil.disk_usage(directory).free < 64 * 1024 * 1024 + pending + extra:
                raise Rejected(507, "INSUFFICIENT_STORAGE")

    @staticmethod
    def name(row):
        name = row["file_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", name):
            raise OSError
        return name

    def remove(self, row):
        with self.directory() as directory:
            try:
                os.unlink(self.name(row), dir_fd=directory)
            except FileNotFoundError:
                pass

    async def receive(self, request, row, validate):
        if row["ready"] or row["archive_state"] == "retry":
            # 丢回执重放也要核对正文，不能用同号换内容。
            await self._copy(request, row, None, validate)
            return
        with self.directory() as directory:
            fd = os.open(self.name(row), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         mode=0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as output:
                await self._copy(request, row, output, validate)
                await run_in_threadpool(output.flush)
                await run_in_threadpool(os.fsync, fd)
            await run_in_threadpool(os.fsync, directory)

    @staticmethod
    async def _copy(request, row, output, validate):
        digest = hashlib.sha256()
        size = 0
        async for chunk in request.stream():
            await run_in_threadpool(validate)
            size += len(chunk)
            if size > row["size"]:
                break
            digest.update(chunk)
            if output is not None:
                await run_in_threadpool(output.write, chunk)
        if size != row["size"] or digest.hexdigest() != row["sha256"]:
            if row["ready"] or row["archive_state"] == "retry":
                raise Rejected(409, "REQUEST_CONFLICT")
            if size > row["size"]:
                raise Rejected(413, "TOO_LARGE")
            raise Rejected(422, "INPUT_MISMATCH")

    @contextmanager
    def open_checked(self, row):
        with self.directory() as directory:
            fd = os.open(self.name(row), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                yield stream

    @staticmethod
    def verify(row, stream):
        before = os.fstat(stream.fileno())
        if before.st_size != row["size"] or hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
            raise Rejected(409, "FILE_CHANGED")
        stream.seek(0)
        return before

    def check(self, row):
        """先在写事务外读回，锁内再检查文件身份，避免长时间阻塞其他设备。"""
        with self.open_checked(row) as stream:
            return self.verify(row, stream)

    def recheck(self, row, before):
        with self.directory() as directory:
            after = os.stat(self.name(row), dir_fd=directory, follow_symlinks=False)
            if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                raise Rejected(409, "FILE_CHANGED")
