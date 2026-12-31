"""托管服务的 WebDAV 配置。地址与凭据只驻留进程内。"""

import os
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from urllib.parse import quote, urlsplit

import httpx


_DEFAULT_ROOT = "录音原件"
_LAN = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


@dataclass(frozen=True, repr=False)
class WebDAV:
    url: str
    user: str
    password: str
    root: str

    @classmethod
    def load(cls):
        url = os.getenv("HOME_WEBDAV_URL", "").strip().rstrip("/")
        user = os.getenv("HOME_WEBDAV_USER", "").strip()
        password = os.getenv("HOME_WEBDAV_PASSWORD", "")
        root = os.getenv("HOME_WEBDAV_ROOT", "").strip() or _DEFAULT_ROOT
        if not (url or user or password) and root == _DEFAULT_ROOT:
            return None
        root = root.strip("/")
        try:
            parsed = urlsplit(url)
            if (not parsed.hostname or "@" in parsed.netloc or "?" in url or "#" in url
                    or parsed.port == 0 or not user or ":" in user or not password.strip()
                    or "\\" in url + root
                    or any(ord(c) < 32 for c in url + user + password + root)
                    or any(p in ("", ".", "..") for p in root.split("/"))):
                raise ValueError
            if parsed.scheme != "https":
                address = ip_address(parsed.hostname)
                if parsed.scheme != "http" or not (address.is_loopback or any(address in net for net in _LAN)):
                    raise ValueError
            return cls(str(httpx.URL(url)), user, password, root)
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Invalid WebDAV configuration") from None

    def path(self, relative: str) -> str:
        return self.url + "/" + quote(self.root + "/" + relative)
