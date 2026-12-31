"""节点连接策略。模式由服务器预设选择，不能从缺少令牌推断。"""

import re
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

import httpx

from . import registry


_NETWORKS = tuple(map(ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
)))


def base_url(value, name, *, mode=None):
    """仅旧 Token 部署保留已登记的主机名。显式模式不做 DNS 解析。"""
    url = value.strip()
    invalid = ValueError(f"{name} 须为受信节点的 http(s)://主机[:端口]，不带路径或凭据")
    if not url.isascii() or not url.isprintable() or any(c in url for c in " @?#%\\"):
        raise invalid
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise invalid from None
    if (not host or parts.scheme not in ("http", "https") or parts.path not in ("", "/")
            or port == 0 or parts.netloc.endswith(":")):
        raise invalid
    try:
        address = ip_address(host)
    except ValueError:
        if (mode is not None or len(host) > 253
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in host.split("."))
                or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:[.](?:0x[0-9a-f]+|[0-9]+))*", host)):
            raise invalid from None
    else:
        local = address.is_loopback
        private = any(address in network for network in _NETWORKS)
        if (not (local or private) or (mode == "local" and not local)
                or (mode == "trusted_network" and not private)):
            raise invalid
    return f"{parts.scheme}://{parts.netloc}"


def headers(mode, token):
    if mode == "token" and token and token.isascii() and token.isprintable() and " " not in token:
        return {"Authorization": f"Bearer {token}"}
    if mode in ("local", "trusted_network") and not token:
        return {}
    raise ValueError("节点访问模式与业务令牌不匹配")


_ID = r"[A-Za-z0-9_-]{1,128}"
_JOB = rf"/v1/jobs/{_ID}"
_READ = {
    "beebox": re.compile(rf"/v1/(health|models|capabilities|jobs)|{_JOB}(/result|/exports/(md|srt))?"),
    "brew": re.compile(rf"/v1/(permissions|capabilities)|{_JOB}(/result|/files(/{_ID}/content)?)?"),
}
_WRITE = {
    "beebox": re.compile(rf"/v1/(files|jobs)|{_JOB}/retry"),
    "brew": re.compile(rf"/v1/(resolve|jobs)|{_JOB}/retry"),
}


def connect(slot, *, on_denied=None):
    """原生模板共用直连客户端。调用者仍须核验实例、声明和本次授权。"""
    if not slot.instance or slot.node not in ("beebox", "beebox_drain", "brew"):
        raise ValueError("托管业务要求已绑定的原生连接")
    node = slot.node
    product = node.removesuffix("_drain")
    origin = httpx.URL(slot.url)
    selected_mode = slot.mode
    auth = headers(slot.mode, slot.token)
    implicit_token = slot.mode == "token" and not slot.explicit_mode

    async def restrict(request):
        url = request.url
        read = request.method == "GET" and _READ[product].fullmatch(url.path)
        write = request.method == "POST" and node == product and _WRITE[product].fullmatch(url.path)
        if (not (read or write) or url != origin.copy_with(path=url.path) or url.fragment
                or request.headers.get_list("authorization") != list(auth.values())
                or request.headers.get("host") != origin.netloc.decode()):
            raise httpx.TransportError("请求超出节点业务范围")
        request.headers.pop("cookie", None)

    async def check_business(response):
        # 在可选导出降级前记录真实拒绝。权限探测预期被拒，另行验证。
        if response.is_redirect:
            await response.aclose()
            raise httpx.TransportError("节点不允许重定向")
        path = response.request.url.path
        if path == "/v1/capabilities" and response.status_code == 200:
            # 权限探测不能区分支持 Token 的可信来源与纯 Token 节点。
            # 唯一兼容例外是未显式选择模式且旧节点没有返回头。
            reported = response.headers.get_list("X-Node-Access-Mode")
            if reported != [selected_mode] and not (implicit_token and not reported):
                await response.aclose()
                raise registry.Unverified
        if (on_denied and response.status_code in (401, 403)
                and path not in ("/v1/models", "/v1/permissions", "/v1/health", "/v1/capabilities")):
            if product == "brew" and path == "/v1/resolve" and response.status_code == 403:
                try:
                    await response.aread()
                except httpx.HTTPError:
                    await on_denied(slot)
                    raise
                if site_restricted(response):
                    return
            await on_denied(slot)
            raise registry.NodeUnready

    client = httpx.AsyncClient(
        base_url=slot.url, headers=auth, trust_env=False, follow_redirects=False, timeout=httpx.Timeout(15, write=300),
        transport=httpx.AsyncHTTPTransport(trust_env=False),
        event_hooks={"request": [restrict], "response": [check_business]},
    )
    return client


def site_restricted(response):
    if response.status_code != 403 or response.request.url.path != "/v1/resolve":
        return False
    try:
        error = response.json()
    except ValueError:
        return False
    return (isinstance(error, dict) and error.get("stage") == "resolve"
            and error.get("error_code") in ("WECHAT_BLOCKED", "X_SUSPENDED", "X_PROTECTED"))
