"""历史录音只按已核对的编号和单段文件名读取。忽略旧库中的绝对路径。"""

import os
import re
import stat
import tempfile
import time
from contextlib import closing

import httpx
from fastapi.responses import StreamingResponse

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


def download(stream, recheck):
    try:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink > 1 or not 0 < before.st_size <= MAX_BYTES:
            raise Rejected(404, "NOT_FOUND")
        recheck()
    except BaseException:
        stream.close()
        raise

    def chunks():
        with closing(stream):
            remaining = before.st_size
            while remaining:
                data = stream.read(min(remaining, CHUNK))
                if not data or os.fstat(stream.fileno()).st_ctime_ns != before.st_ctime_ns:
                    return
                try:
                    recheck()
                except Rejected:
                    return
                remaining -= len(data)
                yield data

    return StreamingResponse(chunks(), media_type="application/octet-stream", headers={
        "Content-Length": str(before.st_size), "Content-Disposition": "attachment",
        "X-Content-Type-Options": "nosniff",
    })
