"""仅向已校验的设备授权签发令牌。调用方负责在同一事务保存摘要与有效期。"""

import hmac
from base64 import urlsafe_b64encode

from oauthlib.common import Request, generate_token
from oauthlib.oauth2 import BearerToken, RequestValidator

# RFC 6750 的 Bearer 允许 ~，应用和目标标识不允许。设备名也保留此串。
CREDENTIAL_PREFIX = "home~"

# OAuthLib 的默认 30 字符较短。48 个独立的 62 进制随机字符提供约 286 位熵。
_issuer = BearerToken(request_validator=RequestValidator(), expires_in=900,
                      token_generator=lambda request: CREDENTIAL_PREFIX + generate_token(length=48))


def issue_device_tokens(*, refreshable: bool, previous: str | None = None, key: str | None = None):
    # 只使用服务端构造的签发上下文，不传入客户端的 URL、参数或授权声明。
    request = Request("urn:home:device", http_method="POST")
    if refreshable:
        request.refresh_token = previous
        request.extra_credentials = {"refresh_expires_in": 30 * 86400}
    tokens = _issuer.create_token(request, refresh_token=refreshable)
    if previous and key:
        # 同一旧凭据和续期编号总得到同一组令牌，丢响应后可原样补发，库里仍只存摘要。
        for name in ("access_token", "refresh_token"):
            digest = hmac.digest(previous.encode(), f"{name}:{key}".encode(), "sha256")
            tokens[name] = CREDENTIAL_PREFIX + urlsafe_b64encode(digest).decode().rstrip("=")
    return tokens
