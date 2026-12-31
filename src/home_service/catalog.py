"""托管入口的原生、旧版连接和只读应用目录。"""

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from anyio import from_thread
from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from . import node_access, registry, voice_node
from .identity import CredentialGuard, bearer, current_device, is_current_admin
from .management import Identifier, management_page, read_form


PROBE_SECONDS = 30
REGISTERED = ("pending", "approved", "paused", "draining")


def _version(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Slot:
    node: str
    url: str = field(repr=False)
    token: str = field(repr=False)
    instance: str | None = field(default=None, repr=False)
    mode: str = "token"
    explicit_mode: bool = True

    @classmethod
    def load(cls, node):
        prefix = f"HOME_{node.upper()}"
        url = os.environ.get(prefix + "_BASE_URL", "").strip()
        token = "" if node == "beebox_drain" else os.environ.get(prefix + "_TOKEN", "").strip()
        mode = os.environ.get(prefix + "_ACCESS_MODE", "token")
        instance = None
        if any(prefix + suffix in os.environ for suffix in ("_INSTANCE_ID", "_BUSINESS_TOKEN", "_ACCESS_MODE")):
            instance = os.environ.get(prefix + "_INSTANCE_ID", "").strip()
            business = os.environ.get(prefix + "_BUSINESS_TOKEN", "").strip()
            if not re.fullmatch("[a-zA-Z0-9_-]{1,128}", instance):
                return None
            token = business
        try:
            node_access.headers(mode, token)
            checked = node_access.base_url(url, prefix + "_BASE_URL", mode=os.getenv(prefix + "_ACCESS_MODE"))
            return cls(node, checked, token, instance, mode, explicit_mode=prefix + "_ACCESS_MODE" in os.environ)
        except ValueError:
            return None

    def fingerprint(self):
        if self.mode != "token":
            return _version(self.node.removesuffix("_drain"), self.url, self.mode, self.instance, "source")
        # 原 Token 配置沿用 H09 摘要，升级不打断已批准连接或旧编号。
        if self.instance:
            return _version(self.node.removesuffix("_drain"), self.url, self.token, self.instance)
        return _version(self.node, self.url, self.token)

    async def probe(self):
        node = self.node
        if self.instance:
            try:
                async with node_access.connect(self) as client, asyncio.timeout(20):
                    if node == "brew":
                        return await registry.inspect_brew(client, self.instance)
                    return await voice_node.inspect_node(client, self.instance)
            except (TimeoutError, ValueError, KeyError, TypeError, httpx.HTTPError, httpx.InvalidURL, voice_node.Unverified):
                return "failed"
        # 未绑定实例的旧预设只允许手动健康探测。
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(trust_env=False), trust_env=False,
                follow_redirects=False, timeout=3, headers=node_access.headers("token", self.token),
            ) as client, asyncio.timeout(15):
                response = await client.get(self.url + "/v1/health")
                health = response.json() if response.status_code == 200 else None
        except (TimeoutError, ValueError, httpx.HTTPError, httpx.InvalidURL):
            return "failed"
        if (not isinstance(health, dict) or health.get("online") is not True
                or health.get("ready") is not True):
            return "failed"
        queue = health.get("queue", {})
        if not isinstance(queue, dict) or queue.get("paused", False) is not False:
            return "failed"
        return "healthy"


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int


class BrewTest(Change):
    confirm_model_probe: bool = False


class Approval(Change):
    capabilities: list[Identifier] | None = None


class Review(Change):
    capability: Identifier


class Grant(Change):
    app: Identifier
    target: Identifier


def invalid_change(status):
    codes = {400: "INVALID_CHANGE", 413: "CHANGE_TOO_LARGE", 415: "JSON_REQUIRED"}
    return JSONResponse({"code": codes[status]}, status_code=status)


def _grant_key(app, target):
    return f"{app}/{target}"


def _can_grant(snapshot, slot):
    return (snapshot["node"] == "beebox" and snapshot["state"] == "approved" and slot is not None
            and (not slot.instance or (snapshot["health"] == "healthy" and "_manifest" in snapshot)))


def _admin_view(db, snapshot, slot):
    if slot:
        snapshot["access_mode"] = slot.mode
    snapshot["can_grant"] = _can_grant(snapshot, slot)
    if snapshot["node"] in ("beebox", "beebox_drain") and "instance_id" in snapshot:
        active, waiting = db.execute("""
            SELECT count(*) FILTER (WHERE state IN ('pending', 'dispatching', 'running')),
                   count(*) FILTER (WHERE state='waiting')
            FROM (
                SELECT state FROM home_transcription_attempts JOIN home_transcription_runs USING(run_id, attempt)
                WHERE instance_id=:instance
                UNION ALL
                SELECT v.state FROM home_link_video v JOIN home_operation_runs o USING(run_id)
                WHERE v.attempt=(SELECT max(attempt) FROM home_link_video WHERE run_id=v.run_id)
                  AND json_extract(o.snapshot, '$.nodes.beebox.instance')=:instance
                UNION ALL
                SELECT replace(j.state, 'queued', 'pending') FROM home_jobs j JOIN home_operation_runs o USING(run_id)
                WHERE j.attempt=(SELECT max(attempt) FROM home_jobs WHERE run_id=j.run_id)
                  AND json_extract(o.snapshot, '$.nodes.beebox.instance')=:instance
            )""", {"instance": snapshot["instance_id"]}).fetchone()
        snapshot.update(bound_jobs=active, waiting=waiting)
    return {k: v for k, v in snapshot.items() if not k.startswith("_")}


def _audit(db, actor, node, action, revision, result, grant_digest=None, scope=None):
    """只存变更范围和结果。与相应写操作共用事务，记录失败时一并回滚。"""
    db.execute("""INSERT INTO home_connection_audit
        (occurred_at, actor, node, action, before_revision, after_revision, result, grant_digest, scope)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (int(time.time()), actor, node, action, revision - 1 if revision else None, revision, result, grant_digest, scope))


class Catalog:
    def __init__(self, path: Path):
        self.credentials = CredentialGuard()
        self.path = path.resolve().as_uri() + "?mode=rw"
        self.slots = {node: Slot.load(node) for node in ("beebox", "brew")}
        if drain := Slot.load("beebox_drain"):
            self.slots["beebox_drain"] = drain
        # 单进程内每实例按探测顺序取证并落库，管理编辑独立并发，绝不跨网络持有库锁。
        self.probes = {node: asyncio.Lock() for node in self.slots}
        with self.connect() as db:
            for node, slot in self.slots.items():
                if slot:
                    suffix = "_BUSINESS_TOKEN" if slot.instance else "_TOKEN"
                    source = f"HOME_{node.upper()}{suffix}"
                    if not self.credentials.independent_token(slot.token, source, db=db):
                        self.slots[node] = None
        self.fingerprints = {node: slot.fingerprint() if slot else None for node, slot in self.slots.items()}
        with self.connect() as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_connections (
                node TEXT PRIMARY KEY, fingerprint TEXT, revision INTEGER NOT NULL, snapshot TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS home_connection_audit (
                event_id INTEGER PRIMARY KEY, occurred_at INTEGER NOT NULL,
                actor TEXT NOT NULL, node TEXT NOT NULL, action TEXT NOT NULL,
                before_revision INTEGER, after_revision INTEGER NOT NULL,
                result TEXT NOT NULL, grant_digest TEXT
            )""")
            if "scope" not in {r[1] for r in db.execute("PRAGMA table_info(home_connection_audit)")}:
                db.execute("ALTER TABLE home_connection_audit ADD COLUMN scope TEXT")
            db.execute("BEGIN IMMEDIATE")
            self.bind_drain(db)
            for node, slot in self.slots.items():
                if node == "beebox_drain":
                    continue
                initial = {"node": node, "state": "available" if slot else "unconfigured",
                           "health": "unknown", "grants": [], "_epochs": {}}
                # 地址或凭据变动即取消原审批。保留递增版本，拒绝旧页面写入。
                changed = db.execute("""INSERT INTO home_connections VALUES (?, ?, 0, ?)
                    ON CONFLICT(node) DO UPDATE SET fingerprint=excluded.fingerprint,
                        snapshot=excluded.snapshot, revision=revision+1
                    WHERE fingerprint IS NOT excluded.fingerprint""",
                    (node, self.fingerprints[node], json.dumps(initial))).rowcount
                if changed:
                    revision = self.read(db, node)["revision"]
                    if slot or revision:
                        _audit(db, "startup", node, "preset", revision, initial["state"],
                               scope=json.dumps({"access_mode": slot.mode if slot else None}))

    def bind_drain(self, db):
        # 在覆盖默认预设前，只有管理员已排空的原配置能转为独立只读连接。
        node = "beebox_drain"
        slot = self.slots.get(node)
        if not slot:
            self.slots.pop(node, None)
            return
        fingerprint = self.fingerprints[node]
        old = db.execute("SELECT snapshot FROM home_connections WHERE node IN ('beebox','beebox_drain') "
                         "AND fingerprint=?", (fingerprint,)).fetchone()
        previous = json.loads(old[0]) if old else {}
        if previous.get("state") != "draining" or previous.get("instance_id") != slot.instance:
            self.slots.pop(node)
            return
        initial = {"node": node, "state": "draining", "health": "unknown", "instance_id": slot.instance,
                   "grants": [], "_epochs": {}}
        changed = db.execute("""INSERT INTO home_connections VALUES (?, ?, 0, ?)
            ON CONFLICT(node) DO UPDATE SET fingerprint=excluded.fingerprint,
                snapshot=excluded.snapshot, revision=revision+1
            WHERE fingerprint IS NOT excluded.fingerprint""", (node, fingerprint, json.dumps(initial))).rowcount
        if changed:
            _audit(db, "startup", node, "preset", self.read(db, node)["revision"], "draining",
                   scope=json.dumps({"access_mode": slot.mode}))

    def connect(self):
        return closing(sqlite3.connect(self.path, uri=True))

    def read(self, db, node):
        version, snapshot, fingerprint = db.execute(
            "SELECT revision, snapshot, fingerprint FROM home_connections WHERE node=?", (node,)
        ).fetchone()
        if fingerprint != self.fingerprints[node]:
            return {"node": node, "state": "unconfigured", "health": "unknown", "grants": [], "revision": version}
        current = json.loads(snapshot)
        if node == "brew":
            registry.filter_destinations(current)
        current["revision"] = version
        if node == "brew" and (slot := self.slots[node]) and not slot.instance:
            current["model_probe"] = True
        if current["health"] == "healthy" and not 0 <= time.time() - current["tested_at"] < 90:
            current["health"] = "stale"
        return current

    def list_connections(self, admin_token):
        with self.connect() as db, db:
            db.execute("BEGIN")
            if not is_current_admin(db, admin_token):
                return JSONResponse({"code": "UNAUTHORIZED", "retryable": False}, status_code=401)
            return {"connections": [_admin_view(db, self.read(db, node), self.slots[node]) for node in self.slots]}

    def operations(self, principal, inbox):
        with self.connect() as db, db:
            db.execute("BEGIN")
            if current_device(db, principal.session_digest) != principal:
                return None
            return inbox.available(db, principal)

    @staticmethod
    def voice_grant_epoch(voice, app, target):
        """已受理的运行另行实测节点，只依赖原应用和目标的连续授权。"""
        if voice["state"] != "approved" or {"app": app, "target": target} not in voice["grants"]:
            return None
        return voice["_epochs"].get(_grant_key(app, target))

    def voice_offers(self, db, principal):
        return self._voice_offers(principal, self.read(db, "beebox"))

    @staticmethod
    def _voice_offers(principal, voice):
        if voice["state"] not in ("approved", "paused", "draining"):
            return []
        allowed = {g["target"]: voice["_epochs"][_grant_key(g["app"], g["target"])]
                   for g in voice["grants"]
                   if g["app"] == principal.app and g["target"] in principal.targets}
        if not allowed:
            return []
        if voice["state"] in ("paused", "draining"):
            reason = "paused"
        elif voice["health"] != "healthy":
            reason = "node_unavailable"
        else:
            if manifest := voice.get("_manifest"):
                offer = {"id": "audio.transcribe", "major": 1, "title": "录音转写", "state": "ready",
                         "input": {"kind": "audio.file", "max_bytes": manifest["limit"],
                                   "formats": list(registry.MEDIA_FORMATS)},
                         "options": [{"id": "subtitles", "type": "boolean", "default": False}],
                         "required_outputs": ["transcript.md"], "optional_outputs": ["subtitles.srt"],
                         "data_use": [{"material": "audio", "destination": "家庭语音服务"}],
                         "delivery_targets": sorted(allowed), "approval": "per_run"}
                offer["offer_revision"] = _version(principal.device_id, principal.app, allowed,
                                                   voice["_approval"], manifest, offer)
                return [offer]
            # H03 只读预设不能用于托管业务。
            reason = "node_unavailable" if "capabilities" in voice else "template_pending"
        offer = _version("audio.transcribe@1", principal.device_id, principal.app, allowed,
                         voice["_approval"], reason)
        return [{"id": "audio.transcribe", "major": 1, "title": "录音转写", "offer_revision": offer,
                 "state": "unavailable", "reason": reason}]

    def duplicate(self, db, node):
        slot = self.slots[node]
        return bool(slot and slot.instance and any(
            self.read(db, other).get("instance_id") == slot.instance for other in self.slots if other != node
        ))

    def apply_probe(self, db, current, health, tested_at, *, manual=False):
        if health == "business_denied":
            current["problem"] = "business_denied"
            current["_denial"] = current["revision"] + 1
            current["_epochs"] = dict.fromkeys(current["_epochs"], current["revision"] + 1)
            health = "failed"
        elif current.get("problem") != "business_denied":
            current.pop("problem", None)
        if self.duplicate(db, current["node"]):
            health = "failed"
            current.setdefault("problem", "duplicate_instance")
        if isinstance(health, dict):
            # 清单可被节点控制。不要把回显的已知凭据持久化或渲染给管理员。
            if any(self.credentials.matches(db, field) for field in registry.exposed_strings(health)):
                health = "failed"
        if isinstance(health, dict):
            health = registry.observe(current, health)
        else:
            current.pop("candidate", None)
        if current.get("problem") == "business_denied":
            if manual and health == "healthy":
                current.pop("problem")
            else:
                health = "failed"
        if tested_at is None:
            # 原任务只核验身份，不刷新健康证据或解除失败。冲突须完整复测后才能核实。
            if health == "failed":
                current["health"] = "failed"
                current.pop("candidate", None)
                current.pop("_recovering", None)
            return
        if health == "failed":
            current.pop("_recovering", None)
        elif not manual and current["health"] == "failed" and not current.get("_recovering"):
            current["_recovering"] = True
            health = "failed"
        else:
            current.pop("_recovering", None)
        current.update(health=health, tested_at=tested_at)

    def merge_probe(self, db, current, health, tested_at, *, restrictions_only=False):
        if current["state"] not in REGISTERED:
            return
        before = current.copy()
        if restrictions_only and isinstance(health, dict):
            if not (registry.anomaly(current, health) or registry.loses_capability_or_readiness(current, health)):
                return
        self.apply_probe(db, current, health, tested_at)
        if restrictions_only:
            # 失效管理员的请求只保留停派证据。即便清单同时带回新增项也不能据此放行。
            current["health"] = "failed"
            current.pop("_recovering", None)
        # 同样的成功证据只续期，避免定时探测打断管理员审核或改变应用版本。
        if current == before:
            return
        changed = (before | {"tested_at": tested_at}) != current
        node = current["node"]
        db.execute("UPDATE home_connections SET snapshot=?, revision=revision+? WHERE node=?",
                   (json.dumps(current), int(changed), node))
        if changed:
            _audit(db, "system", node, "test", current["revision"] + 1, current["health"])

    def background_result(self, node, health, tested_at):
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.merge_probe(db, self.read(db, node), health, tested_at)

    def invalidate_destination(self, db, source, capability, headers, version):
        current = self.read(db, "brew")
        if (current.get("instance_id") != source["instance"]
                or self.fingerprints["brew"] != source["fingerprint"]
                or current.get("_approval") != source["approved"]):
            return False
        cap = next((item for item in current["capabilities"] if item["id"] == capability), None)
        if (not cap or cap["approval"] != "approved"
                or [cap["version"], current.get("_reviews", {}).get(capability)] != version
                or any(cap.get(k) != headers[h] for k, h in registry.MODEL_HEADERS[capability].items())):
            return False
        cap["approval"] = "pending"
        db.execute("UPDATE home_connections SET snapshot=?, revision=revision+1 WHERE node='brew'",
                   (json.dumps(current),))
        _audit(db, "system", "brew", "destination_mismatch", current["revision"] + 1,
               "pending", scope=registry.audit_scope(current, capability))
        return True

    async def business_denied(self, slot):
        node = slot.node
        await run_in_threadpool(self.background_result, node, "business_denied", int(time.time()))

    async def verify_brew(self, client, slot, *, writing):
        if slot.node != "brew" or slot != self.slots["brew"] or not slot.instance:
            raise registry.Unverified
        async with self.probes["brew"]:
            try:
                snapshot = await registry.inspect_brew(client, slot.instance)
            except (registry.TemporaryRead, httpx.TransportError):
                # 交给任务按派单阶段有限退避，不把本次探测记作健康或拒绝。
                raise
            except (ValueError, TypeError, KeyError, registry.Unverified, httpx.HTTPError):
                await run_in_threadpool(self.background_result, "brew", "failed", int(time.time()))
                raise
            await run_in_threadpool(self.background_result, "brew", snapshot, int(time.time()) if writing else None)
            # 每次写入仍须在落盘事务中核对原运行的授权与审批摘要。

    async def verify_voice(self, client, slot, *, writing):
        node = slot.node
        if writing and node == "beebox_drain":
            raise registry.Unverified
        async with self.probes[node]:
            return await self._verify_voice(client, node, slot, writing=writing)

    async def _verify_voice(self, client, node, slot, *, writing):
        with self.connect() as db:
            before = self.read(db, node)
        try:
            snapshot = await voice_node.inspect_node(client, slot.instance, require_ready=writing)
        except (voice_node.TemporaryRead, httpx.TransportError):
            # 暂时中断由原任务的退避策略处理，不延长健康证据。
            raise
        except (ValueError, TypeError, KeyError, registry.Unverified, httpx.HTTPError):
            await run_in_threadpool(self.background_result, node, "failed", int(time.time()))
            raise
        anomaly = registry.anomaly(before, snapshot)
        tested_at = int(time.time()) if writing else None
        await run_in_threadpool(self.background_result, node, snapshot, tested_at)
        if not writing:
            return
        if anomaly or not (selected := registry.speech(snapshot)):
            raise registry.Unverified
        return selected

    async def refresh(self):
        async def check(node, slot):
            async with self.probes[node]:
                with self.connect() as db:
                    current = self.read(db, node)
                    duplicate = self.duplicate(db, node)
                if current["state"] in REGISTERED:
                    health = "failed" if duplicate else await slot.probe()
                    await run_in_threadpool(self.background_result, node, health, int(time.time()))

        await asyncio.gather(*(check(node, slot) for node, slot in self.slots.items()
                               if node != "beebox_drain" and slot and slot.instance))

    async def watch(self):
        while True:
            await asyncio.sleep(PROBE_SECONDS)
            try:
                await self.refresh()
            except sqlite3.Error:
                logging.getLogger(__name__).warning("托管节点核验状态保存失败")

    def change(self, node, action, change, admin_token):
        def conflict():
            return JSONResponse({"code": "CONNECTION_CONFLICT"}, status_code=409)

        with self.connect() as db, db:
            if action == "test":
                # 等待连接探测锁期间管理凭据可能已轮换，外发前先核对，网络期间不持库锁。
                if not is_current_admin(db, admin_token):
                    return JSONResponse({"code": "UNAUTHORIZED", "retryable": False}, status_code=401)
                before = self.read(db, node)
                if before["revision"] != change.revision or before["state"] not in REGISTERED:
                    return conflict()
                if before.get("model_probe") and not change.confirm_model_probe:
                    return conflict()
                health = "failed" if self.duplicate(db, node) else from_thread.run(self.slots[node].probe)
                tested_at = int(time.time())

            db.execute("BEGIN IMMEDIATE")
            if not is_current_admin(db, admin_token):
                if action == "test" and self.slots[node].instance:
                    self.merge_probe(db, self.read(db, node), health, None, restrictions_only=True)
                return JSONResponse({"code": "UNAUTHORIZED", "retryable": False}, status_code=401)
            if isinstance(change, Grant) and self.credentials.matches(db, change.app, change.target):
                return JSONResponse({"code": "INVALID_CHANGE"}, status_code=400)
            # 等待写锁时测试可能已过期，批准和恢复都以此刻读到的健康状态为准。
            current = self.read(db, node)
            state = current["state"]
            scope = None
            if change.revision != current["revision"]:
                if action == "test" and self.slots[node].instance:
                    # 过期管理请求不能通过，但已取得的节点撤回证据仍作用于最新授权。
                    self.merge_probe(db, current, health, tested_at)
                return conflict()
            if action == "add" and state == "available":
                current["state"] = "pending"
            elif action == "test" and state in REGISTERED:
                self.apply_probe(db, current, health, tested_at, manual=True)
            elif (action == "resolve" and "candidate" in current
                  and 0 <= time.time() - current["tested_at"] < 90):
                # 确认候选版本只解决声明冲突。实际业务拒绝仍需另行修复并手动测试。
                status = {"health": "healthy"}
                if current.get("problem") == "business_denied":
                    status = {"health": "failed", "problem": "business_denied"}
                current = {"node": node, "state": "pending", "grants": [], "_epochs": {},
                           "tested_at": current["tested_at"], **status, **current["candidate"]}
            elif action == "approve" and state in ("pending", "paused", "draining") and current["health"] == "healthy":
                if state == "pending" and "capabilities" in current:
                    if not registry.approve_initial(current, change.capabilities):
                        return conflict()
                    scope = registry.audit_scope(current)
                elif change.capabilities is not None:
                    return conflict()
                current["state"] = "approved"
                current["_approval"] = change.revision + 1
            elif action == "pause" and state == "approved":
                current["state"] = "paused"
            elif action == "drain" and state in ("approved", "paused") and "instance_id" in current:
                current["state"] = "draining"
                current["_epochs"] = dict.fromkeys(current["_epochs"], change.revision + 1)
            elif isinstance(change, Review):
                if not registry.review(current, change.capability, action):
                    return conflict()
                scope = registry.audit_scope(current, change.capability)
            elif isinstance(change, Grant) and node == "beebox":
                grant = {"app": change.app, "target": change.target}
                key = _grant_key(change.app, change.target)
                if action == "grant" and _can_grant(current, self.slots[node]) and grant not in current["grants"]:
                    current["grants"].append(grant)
                    current["_epochs"][key] = change.revision + 1
                elif action == "revoke" and grant in current["grants"]:
                    current["grants"].remove(grant)
                    del current["_epochs"][key]
                else:
                    return conflict()
            else:
                return conflict()
            updated = db.execute("""UPDATE home_connections SET snapshot=?, revision=revision+1
                                    WHERE node=? AND revision=?""",
                                 (json.dumps(current), node, change.revision)).rowcount
            if not updated:
                return conflict()
            result = current["health"] if action == "test" else current["state"]
            grant_digest = None
            if isinstance(change, Grant):
                result = "granted" if action == "grant" else "revoked"
                grant_digest = _version(change.app, change.target)
            _audit(db, "admin", node, action, change.revision + 1, result, grant_digest, scope)
            return _admin_view(db, self.read(db, node), self.slots[node])


def mount_catalog(root: FastAPI, admin: FastAPI, device: FastAPI, path: Path, home_id: str, inbox):
    catalog = Catalog(path)
    inbox.catalog = catalog

    @root.get("/manage")
    def manage(request: Request):
        return management_page(request, "catalog.html")

    @admin.get("/v1/connections")
    def connections(request: Request):
        return catalog.list_connections(bearer(request))

    @admin.post("/v1/connections/{node}/{action}")
    async def change_connection(node: str, action: str, request: Request):
        if node not in catalog.slots:
            return JSONResponse({"code": "UNKNOWN_CONNECTION"}, status_code=404)
        if node == "beebox_drain":
            return JSONResponse({"code": "CONNECTION_CONFLICT"}, status_code=409)
        model = Grant if action in ("grant", "revoke") else Change
        if node == "brew" and action == "test":
            model = BrewTest
        if action == "approve":
            model = Approval
        if action in ("accept", "withdraw"):
            model = Review
        change = await read_form(request, model, invalid_change)
        if isinstance(change, JSONResponse):
            return change
        if action == "test":
            async with catalog.probes[node]:
                return await run_in_threadpool(catalog.change, node, action, change, bearer(request))
        return await run_in_threadpool(catalog.change, node, action, change, bearer(request))

    @device.get("/capabilities")
    def capabilities(request: Request):
        principal = request.state.principal
        operations = catalog.operations(principal, inbox)
        if operations is None:
            return JSONResponse({"code": "UNAUTHORIZED", "retryable": False}, status_code=401)
        body = {"document": "app.catalog", "protocol": 1, "home_id": home_id,
                "refresh_after_seconds": 30, "operations": operations}
        tag = '"' + _version(principal.device_id, principal.app, principal.targets, body) + '"'
        headers = {"ETag": tag, "Cache-Control": "private, no-cache", "Vary": "Authorization"}
        conditions = ",".join(request.headers.getlist("if-none-match"))
        if conditions.strip() == "*" or any(item.strip().removeprefix("W/") == tag
                                            for item in conditions.split(",")):
            return Response(status_code=304, headers=headers)
        return JSONResponse(body, headers=headers)
