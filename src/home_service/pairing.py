"""独立托管服务的配对与续期。只有管理路由能指定设备的应用与目标。"""

import json
import re
import secrets
import time
import uuid
from typing import Annotated

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, Field

from .device_tokens import CREDENTIAL_PREFIX, issue_device_tokens
from .identity import CredentialGuard, IdentityStore, _digest, bearer, is_current_admin
from .management import Identifier, management_page, read_form

PAIRING_SECONDS = 300


def unique(values):
    if len(values) != len(set(values)):
        raise ValueError
    return values


def printable(value):
    if not value.isprintable() or not value.strip():
        raise ValueError
    return value


Targets = Annotated[list[Identifier], Field(max_length=16), AfterValidator(unique)]


class Application(BaseModel, extra="forbid"):
    app: Identifier
    device: Annotated[str, Field(max_length=80), AfterValidator(printable)]
    requested_targets: Targets = Field(default_factory=list)


class Approval(BaseModel, extra="forbid"):
    app: Identifier
    check_code: str = Field(pattern=r"^[0-9]{3}-[0-9]{3}$")
    targets: Targets


def invalid_form(status):
    return error(status, "TOO_LARGE" if status == 413 else "INVALID_REQUEST")


def reply(body, status=200):
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def error(status, code, retry_after=None):
    response = reply({"code": code, "retryable": retry_after is not None}, status)
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def initialize(store):
    with store.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS home_pairings (
            pairing_id TEXT PRIMARY KEY, app TEXT NOT NULL, device TEXT NOT NULL, source TEXT NOT NULL,
            requested_targets TEXT NOT NULL, check_code TEXT NOT NULL, proof_digest BLOB NOT NULL,
            poll_after REAL NOT NULL DEFAULT 0, interval_seconds INTEGER NOT NULL DEFAULT 5,
            targets TEXT, created_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending'
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS pairing_proof ON home_pairings(proof_digest)")
        db.execute("""CREATE TABLE IF NOT EXISTS home_installations (
            device_id TEXT PRIMARY KEY, device TEXT NOT NULL, refresh_digest BLOB UNIQUE,
            refresh_until REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS home_spent_refresh (
            digest BLOB PRIMARY KEY, device_id TEXT NOT NULL, valid_until REAL NOT NULL, spent_at REAL NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS spent_until ON home_spent_refresh(valid_until)")
        db.execute("CREATE INDEX IF NOT EXISTS spent_device ON home_spent_refresh(device_id)")
        db.execute("""CREATE TABLE IF NOT EXISTS home_revocations (
            device_id TEXT PRIMARY KEY, revoked_at REAL NOT NULL, reason TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS home_pairing_audit (
            event_id INTEGER PRIMARY KEY, occurred_at REAL NOT NULL,
            actor TEXT NOT NULL, action TEXT NOT NULL, result TEXT NOT NULL,
            pairing_id TEXT, device_id TEXT
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS pairing_audit_device ON home_pairing_audit(device_id)")


def _audit(db, actor, action, result, pairing_id, device_id=None):
    inserted = db.execute("""INSERT INTO home_pairing_audit
                             (occurred_at, actor, action, result, pairing_id, device_id)
                             VALUES (?, ?, ?, ?, ?, ?)""",
                          (time.time(), actor, action, result, pairing_id, device_id)).rowcount
    if inserted != 1:
        raise RuntimeError("配对审计事件写入失败")


def apply(store, form, source, credentials):
    pairing_id = uuid.uuid4().hex
    proof = CREDENTIAL_PREFIX + secrets.token_urlsafe(32)
    with store.transaction() as db:
        now = time.time()
        db.execute("DELETE FROM home_pairings WHERE created_at <= ?", (now - 3600,))
        rows = db.execute("""SELECT source, created_at, state, check_code FROM home_pairings
                             WHERE created_at > ?""", (now - PAIRING_SECONDS,)).fetchall()
        recent = [r for r in rows if r["created_at"] > now - 60]
        active = [r for r in rows if r["state"] in ("pending", "approved")]
        if (len(recent) >= 20 or sum(r["source"] == source for r in recent) >= 5 or
                len(active) >= 30 or sum(r["source"] == source for r in active) >= 10):
            return error(429, "RATE_LIMITED", 60)
        if credentials.matches(db, form.app, form.device, *form.requested_targets):
            return error(400, "INVALID_REQUEST")
        while True:
            digits = f"{secrets.randbelow(1000000):06d}"
            code = digits[:3] + "-" + digits[3:]
            if all(r["check_code"] != code for r in rows):
                break
        db.execute("""INSERT INTO home_pairings
            (pairing_id, app, device, source, requested_targets, check_code, proof_digest, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (pairing_id, form.app, form.device, source, json.dumps(form.requested_targets),
             code, _digest(proof), now))
    return reply({"home_id": store.home_id, "pairing_id": pairing_id, "check_code": code,
                  "proof": proof, "expires_in_seconds": PAIRING_SECONDS, "interval_seconds": 5}, 201)


def decide(store, request, pairing_id, credentials, approval=None):
    with store.transaction() as db:
        if not is_current_admin(db, bearer(request)):
            return error(401, "UNAUTHORIZED")
        row = db.execute("SELECT * FROM home_pairings WHERE pairing_id=?", (pairing_id,)).fetchone()
        if not row or row["created_at"] + PAIRING_SECONDS <= time.time():
            return error(410, "EXPIRED")
        if row["state"] != "pending":
            return error(409, "ALREADY_DECIDED")
        if approval and credentials.matches(db, approval.app, *approval.targets):
            return error(400, "INVALID_REQUEST")
        if approval and (approval.app != row["app"] or approval.check_code != row["check_code"]):
            return error(403, "FORBIDDEN")
        state = "approved" if approval else "denied"
        db.execute("UPDATE home_pairings SET state=?, targets=? WHERE pairing_id=?",
                   (state, json.dumps(approval.targets) if approval else None, pairing_id))
        _audit(db, "admin", "approve" if approval else "deny", state, pairing_id)
        return {"state": state}


def exchange(store, pairing_id, proof):
    with store.transaction() as db:
        now = time.time()
        row = db.execute("SELECT * FROM home_pairings WHERE pairing_id=?", (pairing_id,)).fetchone()
        if not row or not secrets.compare_digest(row["proof_digest"], _digest(proof)):
            return error(403, "FORBIDDEN")
        if row["created_at"] + PAIRING_SECONDS <= now:
            return error(410, "EXPIRED")
        if row["state"] == "denied":
            return error(403, "DENIED")
        if row["state"] == "pending":
            early = now < row["poll_after"]
            interval = min(PAIRING_SECONDS, row["interval_seconds"] + (5 if early else 0))
            db.execute("UPDATE home_pairings SET poll_after=?, interval_seconds=? WHERE pairing_id=?",
                       (now + interval, interval, pairing_id))
            return error(429, "SLOW_DOWN", interval) if early else error(409, "PENDING", interval)
        if row["state"] == "claimed":
            return error(409, "ALREADY_CLAIMED")
        if row["state"] != "approved":
            return error(403, "FORBIDDEN")
        db.execute("UPDATE home_pairings SET state='claimed' WHERE pairing_id=?", (pairing_id,))
        device_id = uuid.uuid4().hex
        tokens = issue_device_tokens(refreshable=True)
        db.execute("""INSERT INTO home_devices(device_id, app, targets, session_digest, expires_at)
                      VALUES (?, ?, ?, ?, ?)""",
                   (device_id, row["app"], row["targets"], _digest(tokens["access_token"]), now + tokens["expires_in"]))
        db.execute("""INSERT INTO home_installations(device_id, device, refresh_digest, refresh_until)
                      VALUES (?, ?, ?, ?)""",
                   (device_id, row["device"], _digest(tokens["refresh_token"]), now + tokens["refresh_expires_in"]))
        _audit(db, "applicant", "claim", "claimed", pairing_id, device_id)
        return issued(store, device_id, row["app"], tokens)


def issued(store, device_id, app, tokens):
    return reply({"home_id": store.home_id, "device_id": device_id, "app": app,
                  "session": tokens["access_token"], "refresh": tokens["refresh_token"],
                  "expires_in_seconds": tokens["expires_in"],
                  "refresh_expires_in_seconds": tokens["refresh_expires_in"]})


def revoke(db, device_id, reason):
    # 保留设备和归属行。撤销的时间和原因只记一次，已绑定的运行可按归属查回。
    inserted = db.execute("""INSERT INTO home_revocations(device_id, revoked_at, reason)
                             VALUES (?, ?, ?) ON CONFLICT(device_id) DO NOTHING""",
                          (device_id, time.time(), reason)).rowcount
    if not inserted:
        return
    claim = db.execute("SELECT pairing_id FROM home_pairing_audit WHERE device_id=? AND action='claim'",
                       (device_id,)).fetchone()
    actor, action = ("admin", "revoke") if reason == "admin" else ("system", reason)
    _audit(db, actor, action, "revoked", claim[0] if claim else None, device_id)
    db.execute("UPDATE home_devices SET expires_at=0 WHERE device_id=?", (device_id,))
    db.execute("DELETE FROM home_spent_refresh WHERE device_id=?", (device_id,))
    db.execute("UPDATE home_installations SET refresh_digest=NULL WHERE device_id=?", (device_id,))


def renew(store, token, key=None):
    with store.transaction() as db:
        now = time.time()
        row = db.execute("""SELECT device_id, app, refresh_until FROM home_installations JOIN home_devices USING(device_id)
                            WHERE refresh_digest=? AND refresh_until>?""", (_digest(token), now)).fetchone()
        if not row:
            spent = db.execute("SELECT device_id FROM home_spent_refresh WHERE digest=? AND valid_until>?",
                               (_digest(token), now)).fetchone()
            if spent and key:
                # 续期编号随首次请求由设备保存，对得上且新凭据还没用过，就是丢响应后的重试。
                tokens = issue_device_tokens(refreshable=True, previous=token, key=key)
                pending = db.execute("""SELECT app FROM home_installations JOIN home_devices USING(device_id)
                                        WHERE device_id=? AND refresh_digest=?""",
                                     (spent["device_id"], _digest(tokens["refresh_token"]))).fetchone()
                if pending:
                    return activate(store, db, spent["device_id"], pending["app"], tokens, now)
            if spent:
                revoke(db, spent["device_id"], "refresh_replay")
            return error(401, "UNAUTHORIZED")
        device_id = row["device_id"]
        db.execute("DELETE FROM home_spent_refresh WHERE valid_until<=?", (now,))
        counts = db.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE spent_at>?)
                               FROM home_spent_refresh WHERE device_id=?""", (now - 60, device_id)).fetchone()
        if counts[0] >= 8192 or counts[1] >= 5:
            return error(429, "RATE_LIMITED", 60)
        db.execute("""INSERT INTO home_spent_refresh(digest, device_id, valid_until, spent_at)
                      VALUES (?, ?, ?, ?)""", (_digest(token), device_id, row["refresh_until"], now))
        tokens = issue_device_tokens(refreshable=True, previous=token, key=key)
        return activate(store, db, device_id, row["app"], tokens, now)


def activate(store, db, device_id, app, tokens, now):
    db.execute("UPDATE home_devices SET session_digest=?, expires_at=? WHERE device_id=?",
               (_digest(tokens["access_token"]), now + tokens["expires_in"], device_id))
    db.execute("UPDATE home_installations SET refresh_digest=?, refresh_until=? WHERE device_id=?",
               (_digest(tokens["refresh_token"]), now + tokens["refresh_expires_in"], device_id))
    return issued(store, device_id, app, tokens)


def mount_pairings(root: FastAPI, admin: FastAPI, store: IdentityStore):
    initialize(store)
    credentials = CredentialGuard()

    @root.post("/v1/pairings")
    async def start(request: Request):
        if request.scope["scheme"] != "https":
            return error(403, "FORBIDDEN")
        if "authorization" in request.headers:
            return error(403, "FORBIDDEN")
        form = await read_form(request, Application, invalid_form)
        if isinstance(form, JSONResponse):
            return form
        source = request.client.host if request.client else "unknown"
        return await run_in_threadpool(apply, store, form, source, credentials)

    @admin.get("/v1/pairings")
    def overview(request: Request):
        with store.transaction(write=False) as db:
            if not is_current_admin(db, bearer(request)):
                return error(401, "UNAUTHORIZED")
            rows = db.execute("""SELECT pairing_id, app, device, source, requested_targets, check_code,
                                 state, created_at FROM home_pairings WHERE created_at > ?
                                 AND state IN ('pending', 'approved')
                                 ORDER BY created_at DESC""", (time.time() - PAIRING_SECONDS,))
            devices = db.execute("""SELECT device_id, app, device, targets, revoked_at, reason,
                CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                     WHEN COALESCE(refresh_until, expires_at) <= ? THEN 'expired'
                     ELSE 'active' END AS state
                FROM home_devices LEFT JOIN home_installations USING(device_id)
                LEFT JOIN home_revocations USING(device_id)""", (time.time(),))
            affected = db.execute("""SELECT device_id, resource_id AS run_id, target, reason,
                                     revoked_at, 'review_required' AS state FROM home_resource_owners
                                     JOIN home_revocations USING(device_id) WHERE kind='run'""")
            return {"home_id": store.home_id,
                    "requests": [dict(r) | {"requested_targets": json.loads(r["requested_targets"])}
                                 for r in rows],
                    "devices": [dict(d) | {"targets": json.loads(d["targets"])} for d in devices],
                    "dispositions": [dict(task) for task in affected]}

    @admin.post("/v1/pairings/{pairing_id}/approve")
    async def approve(request: Request, pairing_id: str):
        grant = await read_form(request, Approval, invalid_form)
        if isinstance(grant, JSONResponse):
            return grant
        return await run_in_threadpool(decide, store, request, pairing_id, credentials, grant)

    @admin.post("/v1/pairings/{pairing_id}/deny")
    def deny(request: Request, pairing_id: str):
        return decide(store, request, pairing_id, credentials)

    @root.post("/v1/pairings/{pairing_id}/exchange")
    def claim(request: Request, pairing_id: str):
        if request.scope["scheme"] != "https":
            return error(403, "FORBIDDEN")
        return exchange(store, pairing_id, bearer(request))

    @root.post("/v1/sessions/refresh")
    def refresh(request: Request):
        if request.scope["scheme"] != "https":
            return error(403, "FORBIDDEN")
        keys = request.headers.getlist("idempotency-key")
        if keys and (len(keys) > 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", keys[0])):
            return error(400, "INVALID_REQUEST")
        return renew(store, bearer(request), *keys)

    @admin.post("/v1/devices/{device_id}/revoke")
    def revoke_device(request: Request, device_id: str):
        with store.transaction() as db:
            if not is_current_admin(db, bearer(request)):
                return error(401, "UNAUTHORIZED")
            if not db.execute("SELECT 1 FROM home_devices WHERE device_id=?", (device_id,)).fetchone():
                return error(404, "NOT_FOUND")
            revoke(db, device_id, "admin")
            return {"state": "revoked"}

    @root.get("/manage/pairings")
    def management(request: Request):
        return management_page(request, "pairing.html")
