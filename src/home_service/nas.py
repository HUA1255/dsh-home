"""仅归档已核验的托管录音。文件名由服务端生成，不向调用方公开存储位置。"""

import hashlib
from base64 import b64encode
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from urllib.parse import quote

import httpx

from .inbox_files import Rejected

PREFIX = "managed-v1"
CHUNK = 1024 * 1024


class ArchiveUnavailable(Rejected):
    def __init__(self):
        super().__init__(503, "ARCHIVE_UNAVAILABLE")


class Archive:
    def __init__(self, dav, row, validate):
        self.dav = dav
        self.row = row
        self.validate = validate

    @contextmanager
    def request(self, method, url, *, body=None, headers=None):
        # 只直连配置的地址，不跟随重定向，不经过代理或记录请求 URL。
        self.validate()
        target = httpx.URL(url)
        connect = HTTPSConnection if target.scheme == "https" else HTTPConnection
        auth = b64encode(f"{self.dav.user}:{self.dav.password}".encode()).decode()
        with closing(connect(target.host, target.port, timeout=30)) as connection:
            connection.request(method, target.raw_path.decode("ascii"), body=body, headers={
                "Authorization": "Basic " + auth, "Connection": "close", "Cache-Control": "no-cache",
                **(headers or {}),
            })
            with connection.getresponse() as response:
                yield response

    def matches(self, url):
        with self.request("GET", url) as response:
            if response.status == 404:
                return False
            if response.status != 200 or response.length not in (None, self.row["size"]):
                raise ArchiveUnavailable()
            digest = hashlib.sha256()
            remaining = self.row["size"]
            while chunk := response.read(min(CHUNK, remaining + 1)):
                self.validate()
                remaining -= len(chunk)
                if remaining < 0:
                    raise ArchiveUnavailable()
                digest.update(chunk)
            if remaining or digest.hexdigest() != self.row["sha256"]:
                raise ArchiveUnavailable()
            return True

    def chunks(self, stream):
        while chunk := stream.read(CHUNK):
            self.validate()
            yield chunk

    def write(self, stream):
        final = self.dav.path(f"{PREFIX}/{self.row['plan_id']}.{self.row['format']}")
        if self.matches(final):
            return
        directory = self.dav.url + "/"
        for component in [*self.dav.root.split("/"), PREFIX]:
            directory += quote(component) + "/"
            with self.request("MKCOL", directory) as response:
                if response.status not in (201, 405):
                    raise ArchiveUnavailable()
        # 同号重试先读回上次的临时文件。即便 PUT 回执丢失，也不会再写一份。
        temp = directory + self.row["file_id"] + ".part"
        if not self.matches(temp):
            with self.request("PUT", temp, body=self.chunks(stream), headers={
                "Content-Length": str(self.row["size"]), "Content-Type": "application/octet-stream",
                "If-None-Match": "*",
            }) as response:
                if response.status != 201:
                    raise ArchiveUnavailable()
            if not self.matches(temp):
                raise ArchiveUnavailable()
        with self.request("MOVE", temp, headers={"Destination": final, "Overwrite": "F"}) as response:
            if response.status not in (201, 412):
                raise ArchiveUnavailable()
        if not self.matches(final):
            raise ArchiveUnavailable()


def save(dav, files, row, validate):
    with files.open_checked(row) as stream:
        before = files.verify(row, stream)
        try:
            Archive(dav, row, validate).write(stream)
        except (HTTPException, OSError, ValueError, httpx.InvalidURL):
            raise ArchiveUnavailable() from None
        return before
