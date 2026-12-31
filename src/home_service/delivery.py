"""原件与转写成果按接收设备和目标封存。旧任务、原件清理与回执彼此独立。"""

import hashlib
import json
import os
import re
import time
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, TypeAdapter, ValidationError

from . import minutes, nas, operations, originals, transcription
from .delivery_writer import DeliveryWriters, WriterRequest
from .identity import bearer, current_device, is_current_admin
from .inbox import FileId, InboxRoute, apply, empty_body
from .inbox_files import Rejected
from .management import Identifier, management_page, read_form

CLAIM_SECONDS = 7 * 86400
MEDIA = {"transcript.md": "text/markdown", "subtitles.srt": "application/x-subrip"}


class Acknowledgement(BaseModel, extra="forbid", strict=True):
    delivery_id: FileId
    target: Identifier
    manifest_version: int


class Redelivery(BaseModel, extra="forbid", strict=True):
    device_id: FileId
    app: Identifier
    target: Identifier
    manifest_version: int


class Deliveries:
    def __init__(self, inbox):
        self.inbox = inbox
        self.store = inbox.store
        with self.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_original_deliveries (
                delivery_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, manifest_version INTEGER NOT NULL,
                device_id TEXT NOT NULL, target TEXT NOT NULL, artifact_id TEXT NOT NULL UNIQUE,
                expires_at INTEGER NOT NULL, receipt_id TEXT UNIQUE, approved_at REAL,
                UNIQUE(run_id, manifest_version, device_id, target))""")
            db.execute("""CREATE INDEX IF NOT EXISTS original_recipient
                ON home_original_deliveries(device_id, target)""")
            db.execute("""CREATE TABLE IF NOT EXISTS home_delivery_parts (
                artifact_id TEXT PRIMARY KEY, delivery_id TEXT NOT NULL,
                role TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
                UNIQUE(delivery_id, role))""")

            db.execute("""CREATE TABLE IF NOT EXISTS home_publications (
                run_id TEXT PRIMARY KEY, source TEXT NOT NULL, missing TEXT NOT NULL, media TEXT NOT NULL,
                primary_role TEXT NOT NULL)""")

            # H06 在成功事务把 next_check 写为当时的时间戳（无延迟）。
            # 只补原设备已成功的成果，不重新派单、补发通知或延长期限。
            legacy = db.execute("""SELECT p.*, a.next_check FROM home_inbox_plans p
                JOIN home_transcription_runs USING(run_id)
                JOIN home_transcription_attempts a USING(run_id,attempt)
                JOIN home_resource_owners o ON o.kind='run' AND o.resource_id=p.run_id
                    AND o.device_id=p.device_id AND o.target=p.target
                WHERE p.operation='audio.transcribe' AND p.confirmed=1 AND p.ready=1
                    AND a.state='succeeded' AND a.next_check>=p.accepted_at
                    AND NOT EXISTS (SELECT 1 FROM home_original_deliveries d WHERE d.run_id=p.run_id)""").fetchall()
            for row in legacy:
                files = transcription.outputs(db, row["run_id"])
                if (files.get("transcript.md") and set(files) <= MEDIA.keys()
                        and (row["subtitles"] or "subtitles.srt" not in files)):
                    self.seal(db, row, files, row["next_check"])

        self.source = """SELECT p.* FROM home_inbox_plans p JOIN home_resource_owners o
            ON o.kind='run' AND o.resource_id=p.run_id AND o.device_id=p.device_id AND o.target=p.target
            WHERE p.confirmed=1 AND p.ready=1 AND p.accepted_at IS NOT NULL
            AND (p.operation='inbox.store' OR EXISTS (SELECT 1 FROM home_publications WHERE run_id=p.run_id)
                OR (p.operation='audio.transcribe' AND EXISTS (
                SELECT 1 FROM home_transcription_runs JOIN home_transcription_attempts USING(run_id,attempt)
                WHERE run_id=p.run_id AND state='succeeded')))"""

        self.visible = f"""SELECT d.*, p.size, p.file_id, p.sha256, p.operation, p.subtitles,
                p.plan_id, p.format, p.archive_state
            FROM home_original_deliveries d JOIN ({self.source}) p ON p.run_id=d.run_id
            JOIN home_resource_owners a ON a.kind='artifact' AND a.resource_id=d.artifact_id
                AND a.device_id=d.device_id AND a.target=d.target
            JOIN home_devices u ON u.device_id=d.device_id AND u.app=p.app
            WHERE d.device_id=? AND p.app=? AND d.target IN (SELECT value FROM json_each(u.targets))
            AND ((p.operation='inbox.store'
                AND EXISTS (SELECT 1 FROM home_inbox_grants WHERE app=p.app AND target=d.target)
                AND EXISTS (SELECT 1 FROM home_inbox_grants WHERE app=p.app AND target=p.target))
            OR (p.operation!='inbox.store' AND (d.approved_at IS NOT NULL
                OR (d.device_id=p.device_id AND d.target=p.target))))"""

    def publish(self, db, row, files, media, source, missing):
        """模板在记录成功的同一事务中发布完整清单，禁止用节点路径作文件名。"""
        allowed = {"text/markdown", "text/plain", "application/json", "application/x-subrip",
                   "image/jpeg", "image/png", "image/gif", "image/webp"}
        primary = operations.BUILTINS[row["operation"]].PRIMARY
        required = operations.original(db, row)["offer"]["required_outputs"]
        if (not files.get(primary) or not set(required) <= files.keys()
                or files.keys() != media.keys() or not allowed.issuperset(media.values())
                or len(set(missing)) != len(missing) or set(missing) & files.keys()
                or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", role) for role in [*files, *missing])
                or any(not isinstance(data, bytes) or not data for data in files.values())):
            raise Rejected(409, "FILE_CHANGED")
        if row["operation"] != "meeting.minutes":
            db.executemany("INSERT INTO home_transcription_outputs VALUES(?,?,?)",
                           [(row["run_id"], role, data) for role, data in files.items()])
        db.execute("INSERT INTO home_publications VALUES (?,?,?,?,?)",
                   (row["run_id"], json.dumps(source), json.dumps(missing), json.dumps(media), primary))
        return self.seal(db, row, files, time.time())

    def seal(self, db, row, files, completed_at):
        """与转写成果及运行成功状态共用一个写事务。只为原提交者封存，不授予新访问权。"""
        parts = [(role, len(content), hashlib.sha256(content).hexdigest()) for role, content in files.items()]
        return self.attach(db, row["run_id"], row["device_id"], row["target"],
                           int(completed_at) + CLAIM_SECONDS, parts)

    @staticmethod
    def attach(db, run_id, device, target, expiry, parts, *, approved_at=None):
        delivery_id = uuid.uuid4().hex
        meta = db.execute("SELECT primary_role FROM home_publications WHERE run_id=?", (run_id,)).fetchone()
        primary_role = meta[0] if meta else "transcript.md"
        primary = None
        for role, size, digest in parts:
            artifact_id = uuid.uuid4().hex
            db.execute("""INSERT INTO home_resource_owners(kind, resource_id, device_id, target)
                VALUES ('artifact', ?, ?, ?)""", (artifact_id, device, target))
            db.execute("""INSERT INTO home_delivery_parts VALUES (?, ?, ?, ?, ?)""",
                       (artifact_id, delivery_id, role, size, digest))
            if role == primary_role:
                primary = artifact_id
        if not primary:
            raise Rejected(409, "FILE_CHANGED")
        return db.execute("""INSERT INTO home_original_deliveries
            (delivery_id, run_id, manifest_version, device_id, target, artifact_id, expires_at, approved_at)
            VALUES (?, ?, 1, ?, ?, ?, ?, ?) RETURNING *""",
            (delivery_id, run_id, device, target, primary, expiry, approved_at)).fetchone()

    def report(self, token):
        with self.store.transaction(write=False) as db:
            if not is_current_admin(db, token):
                raise Rejected(401, "UNAUTHORIZED")
            runs = []
            for row in db.execute("""SELECT p.*, u.expires_at=0 AS revoked
                FROM home_inbox_plans p LEFT JOIN home_devices u ON u.device_id=p.device_id
                WHERE p.run_id IS NOT NULL ORDER BY p.accepted_at DESC, p.rowid DESC"""):
                entry = self.inbox.receipt(db, row)
                if row["operation"] in ("audio.transcribe", "meeting.minutes"):
                    entry["notification"] = self.inbox.notifications.status(db, row["run_id"])
                deliveries = db.execute("""SELECT d.*, u.expires_at=0 AS revoked
                    FROM home_original_deliveries d JOIN home_devices u ON u.device_id=d.device_id
                    WHERE run_id=? ORDER BY d.rowid""", (row["run_id"],)).fetchall()
                items = [{**summary(d), "device_id": d["device_id"], "expires_at": d["expires_at"],
                          "revoked": bool(d["revoked"])} for d in deliveries]
                if row["operation"] == "inbox.store" and not any(d["approved_at"] is None for d in deliveries):
                    # 原样收件由领取端首次列举时登记，不因管理查询创建交付或授权。
                    expiry = int(row["accepted_at"]) + CLAIM_SECONDS
                    items.insert(0, {"device_id": row["device_id"], "target": row["target"], "expires_at": expiry,
                                     "revoked": bool(row["revoked"]),
                                     "status": "expired" if expiry <= time.time() else "pending"})
                runs.append({**entry, "app": row["app"], "target": row["target"], "operation": row["operation"],
                             "accepted_at": row["accepted_at"], "deliveries": items})
            return {"runs": runs}

    def listing(self, user, target):
        with self.store.transaction() as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            scope = (user.device_id, user.app)
            # 已有 H05 记录在首次访问时补登记。写锁下只处理尚未登记的原目标。
            pending = db.execute(self.source + """
                AND p.operation='inbox.store' AND p.device_id=? AND p.app=? AND (? IS NULL OR p.target=?)
                AND EXISTS (SELECT 1 FROM home_inbox_grants WHERE app=p.app AND target=p.target)
                AND NOT EXISTS (SELECT 1 FROM home_original_deliveries d WHERE d.run_id=p.run_id
                    AND d.device_id=p.device_id AND d.target=p.target AND d.manifest_version=1)""",
                (*scope, target, target)).fetchall()
            for row in pending:
                if row["target"] in user.targets:
                    self.original(db, user, row)
            rows = db.execute(self.visible + " AND (? IS NULL OR d.target=?) ORDER BY d.rowid",
                              (*scope, target, target))
            return {"deliveries": [summary(row) for row in rows]}

    def lookup(self, db, user, *, artifact_id=None, delivery_id=None):
        if current_device(db, user.session_digest) != user:
            raise Rejected(401, "UNAUTHORIZED")
        condition = " AND d.delivery_id=?"
        if artifact_id:
            condition = """ AND (CASE WHEN p.operation='inbox.store' THEN d.artifact_id=?3
                ELSE EXISTS (SELECT 1 FROM home_delivery_parts part JOIN home_resource_owners owner
                    ON owner.kind='artifact' AND owner.resource_id=part.artifact_id
                    AND owner.device_id=d.device_id AND owner.target=d.target
                    WHERE part.delivery_id=d.delivery_id AND part.artifact_id=?3) END)"""
        row = db.execute(self.visible + condition, (user.device_id, user.app, artifact_id or delivery_id)).fetchone()
        if not row:
            raise Rejected()
        if artifact_id:
            require_unexpired(row["expires_at"])
        return row

    def acknowledge(self, user, form, delivery_id):
        with self.store.transaction() as db:
            row = self.lookup(db, user, delivery_id=delivery_id)
            body = form.model_dump()
            if any(row[key] != value for key, value in body.items()):
                raise Rejected(409, "DELIVERY_MISMATCH")
            receipt = row["receipt_id"]
            if not receipt:
                require_unexpired(row["expires_at"])
                receipt = uuid.uuid4().hex
                db.execute("UPDATE home_original_deliveries SET receipt_id=? WHERE delivery_id=?",
                           (receipt, delivery_id))
            return {**body, "receipt_id": receipt}

    def renew(self, user, delivery_id):
        """只有原提交设备可以为自己未确认的交付重新计时。另行授权的再交付由管理员决定期限。"""
        with self.store.transaction() as db:
            row = self.lookup(db, user, delivery_id=delivery_id)
            if row["approved_at"] is not None:
                raise Rejected()
            if row["receipt_id"]:
                raise Rejected(409, "ALREADY_ACKNOWLEDGED")
            expiry = int(time.time()) + CLAIM_SECONDS
            db.execute("UPDATE home_original_deliveries SET expires_at=? WHERE delivery_id=?", (expiry, delivery_id))
            return summary(self.lookup(db, user, delivery_id=delivery_id))

    def download(self, user, artifact_id):
        files = self.inbox.files
        with self.store.transaction(write=False) as db:
            row = self.lookup(db, user, artifact_id=artifact_id)
            if row["operation"] != "inbox.store":
                return self.export(db, user, row, artifact_id)
        before = files.check(row)
        with self.store.transaction(write=False) as db:
            self.lookup(db, user, artifact_id=artifact_id)
            files.recheck(row, before)

        def chunks():
            with files.directory() as directory:
                fd = os.open(files.name(row), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    remaining = row["size"]
                    while remaining:
                        data = stream.read(min(remaining, 256 * 1024))
                        now = os.fstat(fd)
                        if not data or not os.path.samestat(before, now) or before.st_ctime_ns != now.st_ctime_ns:
                            return
                        try:
                            with self.store.transaction(write=False) as db:
                                self.lookup(db, user, artifact_id=artifact_id)
                        except Rejected:
                            # 响应头已发出，停止发送。接收方须核对长度与摘要。
                            return
                        remaining -= len(data)
                        yield data

        return StreamingResponse(chunks(), media_type="application/octet-stream", headers={
            "Content-Length": str(row["size"]), "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        })

    def transcript(self, user, run_id):
        def authorize(db):
            row = db.execute("SELECT * FROM home_inbox_plans WHERE run_id=? AND operation='meeting.minutes'",
                             (run_id,)).fetchone()
            if not row:
                raise Rejected()
            transcription.authorize_read(db, user, row)

        with self.store.transaction(write=False) as db:
            authorize(db)
            part = minutes.transcript(db, run_id)
            deadline = part["completed_at"] + CLAIM_SECONDS
            require_unexpired(deadline)

        def chunks():
            for offset in range(0, part["size"], 256 * 1024):
                try:
                    with self.store.transaction(write=False) as db:
                        authorize(db)
                        require_unexpired(deadline)
                except Rejected:
                    return
                yield part["content"][offset:offset + 256 * 1024]

        return StreamingResponse(chunks(), media_type="text/markdown", headers={
            "Content-Length": str(part["size"]), "Content-Disposition": "attachment",
            "X-Content-SHA256": part["sha256"], "X-Content-Type-Options": "nosniff",
        })

    def recording(self, user, run_id, requested):
        """只有提交录音的设备能取回原件。另行授权的再交付不含原件。"""
        def authorize(db):
            row = db.execute("""SELECT * FROM home_inbox_plans WHERE run_id=? AND ready=1
                AND operation IN ('audio.transcribe','meeting.minutes')""", (run_id,)).fetchone()
            if not row:
                raise Rejected()
            transcription.authorize_read(db, user, row)
            return row

        def recheck():
            with self.store.transaction(write=False) as db:
                authorize(db)

        with self.store.transaction(write=False) as db:
            row = authorize(db)
        return originals.managed_audio(self.inbox, row, recheck, requested)

    def export(self, db, user, row, artifact_id):
        part = db.execute("""SELECT * FROM home_delivery_parts p
            JOIN home_transcription_outputs o USING(role)
            WHERE p.artifact_id=? AND p.delivery_id=? AND o.run_id=?""",
            (artifact_id, row["delivery_id"], row["run_id"])).fetchone()
        if (not part or len(part["content"]) != part["size"]
                or hashlib.sha256(part["content"]).hexdigest() != part["sha256"]):
            raise Rejected(409, "FILE_CHANGED")

        def chunks():
            for offset in range(0, part["size"], 256 * 1024):
                try:
                    with self.store.transaction(write=False) as check:
                        self.lookup(check, user, artifact_id=artifact_id)
                except Rejected:
                    return
                yield part["content"][offset:offset + 256 * 1024]

        return StreamingResponse(chunks(), media_type=publication(db, row)["media"][part["role"]], headers={
            "Content-Length": str(part["size"]), "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
        })

    def original(self, db, user, row):
        if row["operation"] != "inbox.store":
            self.inbox.authorize_read(db, user, row)
            saved = db.execute("""SELECT * FROM home_original_deliveries
                WHERE run_id=? AND device_id=? AND target=? AND manifest_version=1""",
                (row["run_id"], user.device_id, row["target"])).fetchone()
            if not saved:
                raise Rejected()
            return saved
        self.inbox.authorize(db, user, row["target"])
        return self.register(db, row, user.device_id, row["target"], owner=user)

    def redeliver(self, token, run_id, form):
        with self.store.transaction() as db:
            if not is_current_admin(db, token):
                raise Rejected(401, "UNAUTHORIZED")
            row = db.execute(self.source + """
                AND p.run_id=? AND p.app=?
                AND (p.operation!='inbox.store' OR (
                    EXISTS (SELECT 1 FROM home_inbox_grants WHERE app=p.app AND target=p.target)
                AND EXISTS (SELECT 1 FROM home_inbox_grants WHERE app=p.app AND target=?)))
                AND EXISTS (SELECT 1 FROM home_devices WHERE device_id=? AND app=p.app
                    AND expires_at>? AND ? IN (SELECT value FROM json_each(targets)))""",
                (run_id, form.app, form.target, form.device_id, time.time(), form.target)).fetchone()
            if not row:
                raise Rejected()
            if form.manifest_version != 1 or (form.device_id, form.target) == (row["device_id"], row["target"]):
                raise Rejected(409, "DELIVERY_MISMATCH")
            if row["operation"] != "inbox.store":
                return summary(self.redirect_transcript(db, row, form))
            require_unexpired(int(row["accepted_at"]) + CLAIM_SECONDS)
            return summary(self.register(db, row, form.device_id, form.target, owner=None))

    def redirect_transcript(self, db, row, form):
        for target in (row["target"], form.target):
            if row["operation"] == "audio.transcribe":
                voice = self.inbox.catalog.read(db, "beebox")
                if not voice.get("_manifest") or self.inbox.catalog.voice_grant_epoch(voice, form.app, target) is None:
                    raise Rejected()
            elif not operations.grant_epoch(db, self.inbox, dict(row) | {"target": target}):
                raise Rejected()
        source = db.execute("""SELECT * FROM home_original_deliveries
            WHERE run_id=? AND device_id=? AND target=? AND manifest_version=1 AND approved_at IS NULL""",
            (row["run_id"], row["device_id"], row["target"])).fetchone()
        if not source:
            raise Rejected()
        require_unexpired(source["expires_at"])
        saved = db.execute("""SELECT * FROM home_original_deliveries
            WHERE run_id=? AND device_id=? AND target=? AND manifest_version=1""",
            (row["run_id"], form.device_id, form.target)).fetchone()
        if saved:
            return saved
        parts = db.execute("SELECT role, size, sha256 FROM home_delivery_parts WHERE delivery_id=?",
                           (source["delivery_id"],)).fetchall()
        return self.attach(db, row["run_id"], form.device_id, form.target,
                           source["expires_at"], parts, approved_at=time.time())

    def register(self, db, row, device_id, target, *, owner):
        key = (row["run_id"], device_id, target)
        saved = db.execute("""SELECT * FROM home_original_deliveries
            WHERE run_id=? AND device_id=? AND target=? AND manifest_version=1""", key).fetchone()
        if saved:
            return saved
        artifact_id = uuid.uuid4().hex
        if owner:
            try:
                self.store.bind_in(db, owner, "artifact", artifact_id, target=target)
            except PermissionError:
                raise Rejected() from None
        else:
            # 独立管理授权已在本事务内核对，管理员不获取、也不冒用接收端的会话。
            db.execute("""INSERT INTO home_resource_owners(kind, resource_id, device_id, target)
                VALUES ('artifact', ?, ?, ?)""", (artifact_id, device_id, target))
        return db.execute("""INSERT INTO home_original_deliveries
            (delivery_id, run_id, manifest_version, device_id, target, artifact_id, expires_at, approved_at)
            VALUES (?, ?, 1, ?, ?, ?, ?, ?) RETURNING *""",
            (uuid.uuid4().hex, *key, artifact_id, int(row["accepted_at"]) + CLAIM_SECONDS,
             None if owner else time.time())).fetchone()

    def claim(self, user, delivery_id):
        with self.store.transaction(write=False) as db:
            row = self.lookup(db, user, delivery_id=delivery_id)
            return manifest(db, row)

    def result(self, user, run_id):
        with self.store.transaction() as db:
            row = db.execute(self.source + " AND p.device_id=? AND p.app=? AND p.run_id=?",
                             (user.device_id, user.app, run_id)).fetchone()
            if not row:
                raise Rejected()
            delivery = self.original(db, user, row)
            return manifest(db, self.lookup(db, user, delivery_id=delivery["delivery_id"]))


def require_unexpired(expires_at):
    if expires_at <= time.time():
        raise Rejected(410, "ARTIFACT_EXPIRED")


def summary(row):
    fields = {key: row[key] for key in ("run_id", "delivery_id", "target", "manifest_version")}
    status = "expired" if row["expires_at"] <= time.time() else "pending"
    return {**fields, "status": "acknowledged" if row["receipt_id"] else status}


def publication(db, row):
    meta = db.execute("SELECT * FROM home_publications WHERE run_id=?", (row["run_id"],)).fetchone()
    if not meta:
        if row["operation"] != "audio.transcribe":
            raise Rejected(409, "FILE_CHANGED")
        return {"media": MEDIA, "primary": "transcript.md",
                "source": {"kind": "audio.file", "file_id": row["file_id"]}}
    return {"media": json.loads(meta["media"]), "primary": meta["primary_role"],
            "source": json.loads(meta["source"]), "missing": json.loads(meta["missing"])}


def manifest(db, row):
    require_unexpired(row["expires_at"])
    expiry = datetime.fromtimestamp(row["expires_at"], UTC).isoformat().replace("+00:00", "Z")
    if row["operation"] != "inbox.store":
        parts = db.execute("""SELECT * FROM home_delivery_parts WHERE delivery_id=? ORDER BY role DESC""",
                           (row["delivery_id"],)).fetchall()
        meta = publication(db, row)
        roles = {part["role"] for part in parts}
        if meta["primary"] not in roles or ("missing" in meta and roles != meta["media"].keys()):
            raise Rejected(409, "FILE_CHANGED")
        # 归档位置只给提交者，写相对路径，不含存储地址。
        archive = ({"archive": {"path": f"{nas.PREFIX}/{row['plan_id']}.{row['format']}"}}
                   if row["archive_state"] == "stored" and row["approved_at"] is None else {})
        return {**archive, "run_id": row["run_id"], "manifest_version": row["manifest_version"],
                "target": row["target"], "delivery_id": row["delivery_id"],
                "source": meta["source"], "expires_at": expiry,
                "artifacts": [{"id": p["artifact_id"], "role": p["role"], "media_type": meta["media"][p["role"]],
                               "bytes": p["size"], "sha256": p["sha256"]} for p in parts],
                "missing": meta.get("missing", ["subtitles.srt"] if row["subtitles"] and len(parts) == 1 else [])}
    return {"run_id": row["run_id"], "manifest_version": row["manifest_version"],
            "target": row["target"], "delivery_id": row["delivery_id"],
            "source": {"kind": "file", "file_id": row["file_id"]}, "expires_at": expiry,
            "artifacts": [{"id": row["artifact_id"], "role": "original",
                           "media_type": "application/octet-stream", "bytes": row["size"],
                           "sha256": row["sha256"]}], "missing": []}


def mount_delivery(root, admin_app, device_app, inbox):
    @root.get("/manage/runs")
    def page(request: Request):
        return management_page(request, "runs.html")

    deliveries = inbox.deliveries = Deliveries(inbox)
    inbox.remote, inbox.checked = originals.RemoteCopy(), {}
    device = APIRouter(route_class=InboxRoute)
    admin = APIRouter(route_class=InboxRoute)

    async def no_query(request: Request):
        if request.query_params:
            raise Rejected(400, "INVALID_REQUEST")

    fixed = [Depends(no_query)]

    writers = DeliveryWriters(inbox.store)

    @device.post("/deliveries/writer", dependencies=fixed)
    async def writer(request: Request):
        return await apply(request, WriterRequest, writers.update)

    @device.get("/runs/{run_id}/transcript", dependencies=fixed)
    def transcript(request: Request, run_id: str):
        return deliveries.transcript(request.state.principal, run_id)

    @device.get("/runs/{run_id}/original", dependencies=fixed)
    def original(request: Request, run_id: str):
        return deliveries.recording(request.state.principal, run_id, request.headers.get("range"))

    @device.get("/runs/{run_id}/result", dependencies=fixed)
    def result(request: Request, run_id: str):
        return deliveries.result(request.state.principal, run_id)

    target_id = TypeAdapter(Identifier)

    @device.get("/deliveries")
    def listing(request: Request):
        targets = request.query_params.getlist("target")
        if len(targets) > 1 or set(request.query_params) - {"target"}:
            raise Rejected(400, "INVALID_REQUEST")
        try:
            target = target_id.validate_python(targets[0]) if targets else None
        except ValidationError:
            raise Rejected(400, "INVALID_REQUEST") from None
        return deliveries.listing(request.state.principal, target)

    @device.get("/artifacts/{artifact_id}/content", dependencies=fixed)
    def download(request: Request, artifact_id: str):
        return deliveries.download(request.state.principal, artifact_id)

    @device.post("/deliveries/{delivery_id}/ack", dependencies=fixed)
    async def acknowledge(request: Request, delivery_id: str):
        return await apply(request, Acknowledgement, deliveries.acknowledge, delivery_id)

    @device.post("/deliveries/{delivery_id}/renew", dependencies=fixed)
    async def renew(request: Request, delivery_id: str):
        await empty_body(request)
        return await run_in_threadpool(deliveries.renew, request.state.principal, delivery_id)

    @device.get("/deliveries/{delivery_id}/result", dependencies=fixed)
    def claim(request: Request, delivery_id: str):
        return deliveries.claim(request.state.principal, delivery_id)

    @admin.get("/v1/runs", dependencies=fixed)
    def report(request: Request):
        return deliveries.report(bearer(request))

    @admin.post("/v1/runs/{run_id}/redeliver", dependencies=fixed)
    async def redeliver(request: Request, run_id: str):
        def invalid(status):
            raise Rejected(status, "INVALID_REQUEST")

        form = await read_form(request, Redelivery, invalid)
        return await run_in_threadpool(deliveries.redeliver, bearer(request), run_id, form)

    admin_app.include_router(admin)
    device_app.include_router(device)
