"""历史录音只按已核对的编号和单段文件名读取。忽略旧库中的绝对路径。"""

import os
import re
import stat
import tempfile
import threading
import time
from contextlib import closing

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from . import nas
from .inbox import MAX_BYTES
from .inbox_files import Rejected

CHUNK = 256 * 1024


def safe_filename(name):
    return (isinstance(name, str) and name.isprintable() and 0 < len(name.encode()) <= 255
            and name not in (".", "..") and not re.search(r"[/\\]|%[a-fA-F0-9]{2}", name))


def local_audio(root, record_id, name):
    if not root or not os.path.isabs(root):
        raise Rejected(404, "NOT_FOUND")
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent = os.open(root, directory)
        try:
            folder = os.open(record_id, directory, dir_fd=parent)
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            finally:
                os.close(folder)
        finally:
            os.close(parent)
    except OSError:
        raise Rejected(404, "NOT_FOUND") from None
    return os.fdopen(fd, "rb")


def remote_audio(dav, record_id, name, recheck):
    """先在匿名临时文件核对长度。禁止代理、重定向、解压及回写原件。"""
    deadline = time.monotonic() + 120
    request = httpx.Request("GET", dav.path(record_id + "/" + name),
                            headers={"Accept-Encoding": "identity"},
                            extensions={"timeout": httpx.Timeout(15, connect=5).as_dict()})
    request = next(httpx.BasicAuth(dav.user, dav.password).auth_flow(request))
    # 直接调用传输层，避免客户端请求日志记录存储路径和原始文件名。
    output = tempfile.TemporaryFile()
    try:
        with httpx.HTTPTransport(trust_env=False) as transport, closing(transport.handle_request(request)) as response:
            if response.status_code == 404:
                raise Rejected(404, "NOT_FOUND")
            length = response.headers.get("Content-Length", "")
            if (response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity"
                    or not re.fullmatch("[0-9]{1,10}", length) or not 0 < int(length) <= MAX_BYTES):
                raise Rejected(503, "HISTORY_UNAVAILABLE")
            remaining = int(length)
            since_check = 0
            for chunk in response.iter_raw():
                remaining -= len(chunk)
                if remaining < 0 or time.monotonic() > deadline:
                    raise Rejected(503, "HISTORY_UNAVAILABLE")
                since_check += len(chunk)
                if since_check >= CHUNK:
                    recheck()
                    since_check = 0
                output.write(chunk)
            if remaining:
                raise Rejected(503, "HISTORY_UNAVAILABLE")
        output.seek(0)
        return output
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        output.close()
        raise Rejected(503, "HISTORY_UNAVAILABLE") from None
    except BaseException:
        output.close()
        raise


class RemoteCopy:
    """拖动播放会连续发出多个区间请求。只留最近一份归档副本，闲置后删除，不为每次拖动重新下载。"""

    IDLE = 600

    def __init__(self):
        self.lock = threading.Lock()
        self.key = self.file = self.timer = None

    def open(self, key, load):
        with self.lock:
            if self.key != key:
                self.drop()
                self.file, self.key = load(), key
            if self.timer:
                self.timer.cancel()
            self.timer = threading.Timer(self.IDLE, self.expire, (key,))
            self.timer.daemon = True
            self.timer.start()
            return os.fdopen(os.dup(self.file.fileno()), "rb")

    def expire(self, key):
        with self.lock:
            if self.key == key:
                self.drop()

    def drop(self):
        if self.file:
            self.file.close()
        self.key = self.file = None


def byte_range(header, size):
    """只支持单个区间。格式不认识时按整份返回，越界返回空区间。"""
    match = re.fullmatch(r"bytes=([0-9]{0,15})-([0-9]{0,15})", header or "")
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        return range(max(0, size - int(last)), size)
    if last and int(last) < int(first):
        return None
    return range(int(first), min(int(last) + 1 if last else size, size))


def download(stream, recheck, *, requested=None, media_type="application/octet-stream", headers=None):
    try:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink > 1 or not 0 < before.st_size <= MAX_BYTES:
            raise Rejected(404, "NOT_FOUND")
        recheck()
    except BaseException:
        stream.close()
        raise
    size = before.st_size
    part = byte_range(requested, size)
    if part is not None and not part:
        stream.close()
        return JSONResponse({"code": "RANGE_NOT_SATISFIABLE", "retryable": False}, status_code=416,
                            headers={"Content-Range": f"bytes */{size}"})
    selected = range(size) if part is None else part

    def chunks():
        with closing(stream):
            position = selected.start
            while position < selected.stop:
                # 归档副本由多个请求共用，不移动文件位置。
                data = os.pread(stream.fileno(), min(selected.stop - position, CHUNK), position)
                if not data or os.fstat(stream.fileno()).st_ctime_ns != before.st_ctime_ns:
                    return
                try:
                    recheck()
                except Rejected:
                    return
                position += len(data)
                yield data

    sent = {} if part is None else {"Content-Range": f"bytes {part.start}-{part.stop - 1}/{size}"}
    return StreamingResponse(chunks(), status_code=200 if part is None else 206, media_type=media_type, headers={
        "Content-Length": str(len(selected)), "Content-Disposition": "attachment", "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff", **sent, **(headers or {}),
    })


AUDIO_TYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "wav": "audio/wav", "flac": "audio/flac",
               "ogg": "audio/ogg", "opus": "audio/ogg", "webm": "video/webm", "mp4": "video/mp4", "mov": "video/quicktime"}


def managed_audio(inbox, row, recheck, requested):
    """先读收件目录里的原件，已手动移除时读归档。两处都按提交时的大小和摘要核对。"""
    def archived():
        try:
            copy = remote_audio(inbox.webdav, nas.PREFIX, f"{row['plan_id']}.{row['format']}", recheck)
        except Rejected as exc:
            if exc.status == 503:
                raise nas.ArchiveUnavailable() from None
            raise
        try:
            inbox.files.verify(row, copy)
        except BaseException:
            copy.close()
            raise
        return copy

    try:
        with inbox.files.directory() as directory:
            fd = os.open(inbox.files.name(row), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stream = os.fdopen(fd, "rb")
    except FileNotFoundError:
        if row["archive_state"] != "stored" or not inbox.webdav:
            raise Rejected(404, "ORIGINAL_MISSING") from None
        try:
            stream = inbox.remote.open(row["file_id"], archived)
        except Rejected as exc:
            if exc.status == 404:
                raise Rejected(404, "ORIGINAL_MISSING") from None
            raise
    else:
        try:
            info = os.fstat(fd)
            identity = (info.st_ino, info.st_size, info.st_ctime_ns)
            # 每次拖动都重算整份摘要太慢。文件没变过就沿用上次的核对结果。
            if inbox.checked.get(row["file_id"]) != identity:
                inbox.files.verify(row, stream)
                inbox.checked[row["file_id"]] = identity
        except BaseException:
            stream.close()
            raise
    return download(stream, recheck, requested=requested, headers={"X-Content-SHA256": row["sha256"]},
                    media_type=AUDIO_TYPES.get(row["format"], "application/octet-stream"))
