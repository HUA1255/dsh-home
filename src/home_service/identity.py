"""各协议按路由挂载，各自鉴权。旧业务密钥始终只属于旧调用者。"""

import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from .config import Settings

ADMIN_TOKEN_BYTES = 32


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass(frozen=True)
class Principal:
    role: Literal["legacy", "admin", "device"]
    device_id: str | None = None
    app: str | None = None
    targets: tuple[str, ...] = ()
    session_digest: bytes | None = field(default=None, repr=False)


ResourceKind = Literal["run", "artifact"]


# 绑定和读取都在同一条 SQL 内复核会话与授权，避免使用过期或已撤销的身份。
_DEVICE_SCOPE = """device_id=:device_id AND app=:app AND session_digest=:digest AND expires_at>:now
                   AND :target IN (SELECT value FROM json_each(targets))"""


def _resource_params(caller: Principal, kind: ResourceKind, resource_id: str, target: str) -> dict | None:
    if caller.role != "device" or target not in caller.targets:
        return None
    return {"device_id": caller.device_id, "app": caller.app, "digest": caller.session_digest,
            "now": time.time(), "target": target, "kind": kind, "resource_id": resource_id}


def parse_device_targets(raw: object) -> tuple[str, ...] | None:
    """空数组表示未授予目标。记录损坏时拒绝整个授权。"""
    if not isinstance(raw, str):
        return None
    try:
        targets = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets):
        return None
    return tuple(targets)


def current_device(db, digest: bytes) -> Principal | None:
    device = db.execute(
        "SELECT device_id, app, targets, expires_at FROM home_devices WHERE session_digest=?", (digest,)
    ).fetchone()
    if device and device[3] > time.time():
        targets = parse_device_targets(device[2])
        if targets is not None:
            return Principal("device", device[0], device[1], targets, digest)
    return None


class IdentityStore:
    """与旧任务共用库，不改旧表。只存高熵随机凭据的摘要。"""

    def __init__(self, path: Path, *, migrate: bool = False):
        self._path = path.resolve().as_uri() + "?mode=rw"
        if migrate:
            self._migrate()
        with self._connect() as db:
            row = db.execute("SELECT home_id FROM home_identity").fetchone()
            if row is None:
                raise ValueError("请先启动 home 完成数据库升级")
            self.home_id = row[0]

    def _migrate(self):
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_identity (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                home_id TEXT NOT NULL, admin_digest BLOB
            )""")
            db.execute("INSERT OR IGNORE INTO home_identity(singleton, home_id) VALUES (1, ?)",
                       (uuid.uuid4().hex,))
            db.execute("""CREATE TABLE IF NOT EXISTS home_devices (
                device_id TEXT PRIMARY KEY NOT NULL, app TEXT NOT NULL, targets TEXT NOT NULL,
                session_digest BLOB UNIQUE NOT NULL, expires_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS home_resource_owners (
                kind TEXT NOT NULL CHECK(kind IN ('run', 'artifact')), resource_id TEXT NOT NULL,
                device_id TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY (kind, resource_id)
            )""")

    def _connect(self):
        return closing(sqlite3.connect(self._path, uri=True, isolation_level=None))

    @contextmanager
    def transaction(self, *, write=True):
        """在读状态之前取得写锁，防止多个进程对同一授权重复签发。"""
        with self._connect() as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def local_admin(self, *, rotate: bool = False) -> str:
        token = secrets.token_urlsafe(ADMIN_TOKEN_BYTES)
        with self._connect() as db:
            changed = db.execute("UPDATE home_identity SET admin_digest=? WHERE (admin_digest IS NOT NULL)=?",
                                 (_digest(token), rotate)).rowcount
            if not changed:
                raise ValueError("管理员尚未初始化" if rotate else "管理员已初始化")
        return token

    def approve_device(self, admin_token: str, *, app: str, targets: list[str]) -> str:
        """仅供服务端审批流程使用，设备编号和会话均由 home 分配。"""
        if not isinstance(targets, list) or any(not isinstance(value, str) or not value.strip()
                                                for value in (app, *targets)):
            raise ValueError("应用和收件目标均需有效标识")
        from .device_tokens import issue_device_tokens

        issued = issue_device_tokens(refreshable=False)
        token = issued["access_token"]
        with self._connect() as db:
            approved = db.execute(
                """INSERT INTO home_devices(device_id, app, targets, session_digest, expires_at)
                   SELECT ?, ?, ?, ?, ? FROM home_identity WHERE admin_digest=?""",
                (uuid.uuid4().hex, app, json.dumps(targets), _digest(token), time.time() + issued["expires_in"],
                 _digest(admin_token)),
            ).rowcount
            if not approved:
                raise PermissionError("仅管理员可批准设备")
        return token

    def authenticate(self, token: str) -> Principal | None:
        digest = _digest(token)
        with self._connect() as db:
            saved = db.execute("SELECT admin_digest FROM home_identity").fetchone()[0]
            if saved and secrets.compare_digest(saved, digest):
                return Principal("admin")
            return current_device(db, digest)

    def bind(self, owner: Principal, kind: ResourceKind, resource_id: str, *, target: str) -> None:
        """只绑定服务端新分配的编号，禁止改绑和越过已批准的目标。"""
        with self._connect() as db:
            self.bind_in(db, owner, kind, resource_id, target=target)

    @staticmethod
    def bind_in(db, owner: Principal, kind: ResourceKind, resource_id: str, *, target: str) -> None:
        """让调用方在同一事务提交资源与归属。"""
        params = _resource_params(owner, kind, resource_id, target)
        if params is None:
            raise PermissionError("设备未获该目标的授权")
        created = db.execute(
            f"""INSERT INTO home_resource_owners(kind, resource_id, device_id, target)
                SELECT :kind, :resource_id, device_id, :target FROM home_devices
                WHERE {_DEVICE_SCOPE}
                ON CONFLICT(kind, resource_id) DO NOTHING""",
            params,
        ).rowcount
        if not created:
            raise PermissionError("无法绑定此资源")

    def can_access(self, caller: Principal, kind: ResourceKind, resource_id: str, *, target: str) -> bool:
        """caller 必须来自本次请求的认证结果，target 与编号均须符合落库的归属。"""
        with self._connect() as db:
            params = _resource_params(caller, kind, resource_id, target)
            if params is None:
                return False
            return db.execute(
                f"""SELECT 1 FROM home_resource_owners JOIN home_devices USING(device_id)
                    WHERE kind=:kind AND resource_id=:resource_id AND target=:target AND {_DEVICE_SCOPE}""",
                params,
            ).fetchone() is not None


def bearer(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        return ""
    scheme, _, token = values[0].partition(" ")
    return token if scheme.lower() == "bearer" else ""


class CredentialGuard:
    """检查即将公开的字段。仅保留节点凭据摘要，管理员轮换以写事务中的记录为准。"""

    def __init__(self):
        keys = ("HOME_BEEBOX_TOKEN", "HOME_BEEBOX_BUSINESS_TOKEN", "HOME_BEEBOX_DRAIN_BUSINESS_TOKEN",
                "HOME_BREW_TOKEN", "HOME_BREW_BUSINESS_TOKEN", "HOME_NOTIFY_TOKEN")
        services = ("HOME_ACCESS_KEY", "HOME_WEBDAV_PASSWORD", "HOME_ASR_TOKEN",
                    "HOME_SMTP_PASSWORD", "HOME_OPENCODE_API_KEY")
        self._configured = {key: (len(token), _digest(token)) for key in keys + services
                            if (token := os.environ.get(key, "").strip())}
        self._nodes = [self._configured[key] for key in keys if key in self._configured]

    def independent_token(self, token: str, source: str, *, other=(), db=None) -> bool:
        """只排除本连接实际选择的变量，不能假定调用者给的 token 一定来自环境。"""
        if not token:
            return True  # 缺少必需的 Token 由连接模式校验拒绝
        if len(token) > 256 or any(token == value.strip() for value in other):
            return False
        candidate = len(token), _digest(token)
        if any(value == candidate for key, value in self._configured.items() if key != source):
            return False
        return db is None or not self.matches(db, token, include_nodes=False)

    def node_token_reused(self, token: str) -> bool:
        # 即使另一预设没有可用地址，也不能把它的令牌发到本节点。
        return self._nodes.count((len(token), _digest(token))) > 1

    def matches(self, db, *fields: str, include_nodes=True) -> bool:
        from .device_tokens import CREDENTIAL_PREFIX

        if any(CREDENTIAL_PREFIX in value for value in fields):
            return True
        known = self._nodes.copy() if include_nodes else []
        admin = db.execute("SELECT admin_digest FROM home_identity").fetchone()[0]
        if admin:
            # token_urlsafe 的无填充 base64 长度。设备名也可能包含前缀或空格。
            known.append(((ADMIN_TOKEN_BYTES * 8 + 5) // 6, admin))
        if any(secrets.compare_digest(_digest(value[i:i + length]), digest)
               for length, digest in known for value in fields
               for i in range(len(value) - length + 1)):
            return True

        # 旧版的 32 字节 urlsafe 和 OAuthLib 凭据没有保留前缀。只按有界输入
        # 生成候选摘要并走索引，避免按设备数或已用续期记录数扫描。最长表单共 734 个窗口。
        candidates = {_digest(value[i:i + length])
                      for value in fields for length in (43, 48)
                      for i in range(len(value) - length + 1)}
        if not candidates:
            return False
        placeholders = ",".join(["(?)"] * len(candidates))
        # 仅启用旧网关的数据库还没有配对表或续期记录。
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_pairings'").fetchone():
            return db.execute(f"""WITH candidates(value) AS (VALUES {placeholders})
                SELECT 1 FROM candidates WHERE value IN (SELECT session_digest FROM home_devices)
                LIMIT 1""", tuple(candidates)).fetchone() is not None
        return db.execute(f"""WITH candidates(value) AS (VALUES {placeholders})
            SELECT 1 FROM candidates WHERE value IN (SELECT proof_digest FROM home_pairings)
                OR value IN (SELECT session_digest FROM home_devices)
                OR value IN (SELECT refresh_digest FROM home_installations)
                OR value IN (SELECT digest FROM home_spent_refresh)
            LIMIT 1""", tuple(candidates)).fetchone() is not None


def is_current_admin(db, token: str) -> bool:
    """管理操作在同一事务内复核凭据，避免沿用请求进入时的授权。"""
    return db.execute("SELECT 1 FROM home_identity WHERE admin_digest=?", (_digest(token),)).fetchone() is not None


def gateway(legacy: FastAPI, settings: "Settings", lifespan) -> FastAPI:
    identities = IdentityStore(settings.db_path, migrate=True)
    guard = CredentialGuard()
    with identities.transaction(write=False) as db:
        for node in ("beebox", "brew"):
            if getattr(settings, node + "_access_mode") == "token" and not guard.independent_token(
                    getattr(settings, node + "_token"), f"HOME_{node.upper()}_BUSINESS_TOKEN", db=db):
                raise RuntimeError("节点业务凭据不得与 home、设备或其他节点共用")
    root = FastAPI(lifespan=lifespan, openapi_url=None)
    _mount_identity_routes(root, identities, legacy_key=settings.access_key)
    # Mount 的 path 通配符不匹配换行，会让旧请求编号校验误报 404。
    root.router.default = legacy
    return root


def create_managed_app() -> FastAPI:
    """供本机反代单独启动，复用已有身份，不加载旧业务或启动旧队列。"""
    try:
        identities = IdentityStore(Path(os.environ["HOME_DB_PATH"]))
    except (KeyError, OSError, sqlite3.Error, ValueError):
        raise RuntimeError("请将 HOME_DB_PATH 指向已升级且可访问的 home 数据库") from None
    from .inbox import lifespan

    root = FastAPI(openapi_url=None, lifespan=lifespan)
    _mount_identity_routes(root, identities)
    return root


def _mount_identity_routes(root: FastAPI, identities: IdentityStore, *, legacy_key: str | None = None) -> None:
    admin = FastAPI(openapi_url=None)
    device = FastAPI(openapi_url=None)

    if legacy_key is None:
        from .pairing import mount_pairings

        mount_pairings(root, admin, identities)

    @admin.middleware("http")
    @device.middleware("http")
    async def managed_access(request: Request, call_next):
        token = bearer(request)
        if legacy_key and token and secrets.compare_digest(token.encode(), legacy_key.encode()):
            principal = Principal("legacy")
        else:
            principal = await run_in_threadpool(identities.authenticate, token) if token else None
        if not principal:
            return JSONResponse({"code": "UNAUTHORIZED", "retryable": False}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        if request.scope["scheme"] != "https" or principal.role != ("admin" if request.app is admin else "device"):
            return JSONResponse({"code": "FORBIDDEN", "retryable": False}, status_code=403,
                                headers={"Cache-Control": "no-store"})
        request.state.principal = principal
        response = await call_next(request)
        catalog = (legacy_key is None and principal.role == "device" and request.method == "GET"
                   and request.scope["path"] == "/v1/capabilities" and response.status_code in (200, 304)
                   and response.headers.getlist("Cache-Control") == ["private, no-cache"])
        if not catalog:
            response.headers["Cache-Control"] = "no-store"
        return response

    @admin.get("/v1/identity")
    def admin_identity():
        return {"home_id": identities.home_id, "role": "admin"}

    @device.get("/identity")
    def device_identity(request: Request):
        principal = request.state.principal
        return {"home_id": identities.home_id, "role": principal.role, "device_id": principal.device_id,
                "app": principal.app, "targets": principal.targets}

    if legacy_key is None:
        from .catalog import mount_catalog
        from .inbox import mount_inbox

        path = Path(os.environ["HOME_DB_PATH"])
        inbox = mount_inbox(admin, device, identities, path)
        from .delivery import mount_delivery
        mount_delivery(root, admin, device, inbox)
        root.state.inbox = inbox
        mount_catalog(root, admin, device, path, identities.home_id, inbox)
    root.mount("/admin", admin)
    root.mount("/v1", device)
