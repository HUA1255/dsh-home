"""设备的长期凭据。只签发一次，一直有效，直到管理员撤销。调用方负责在同一事务保存摘要。"""

import secrets

# RFC 6750 的 Bearer 允许 ~，应用和目标标识不允许。设备名也保留此串。
CREDENTIAL_PREFIX = "home~"
# 库里用截止时间判断授权是否有效，撤销写 0，长期凭据写公元 9999 年底。
NEVER = 253402300799


def issue_token():
    return CREDENTIAL_PREFIX + secrets.token_urlsafe(32)
