"""独立托管收件箱。配对、应用授权和每次上传确认互相独立。"""

import asyncio
import errno
import json
import logging
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from anyio import CancelScope, fail_after
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StrictBool, RootModel, model_validator
from starlette.requests import ClientDisconnect

from . import nas, notify, operations, recovery, registry, summary, transcription
from .catalog import Grant, _version, invalid_change
from .identity import CredentialGuard, bearer, current_device, is_current_admin
from .inbox_files import InboxFiles, Rejected
from .management import Identifier, read_form
from .webdav import WebDAV

RECORDINGS = ("audio.transcribe", "meeting.minutes")
MAX_BYTES = 500 * 1024 * 1024
DESTINATION = "home 本机收件箱"
RETENTION = "until_manual_removal"
PLAN_SECONDS = 300
UPLOAD_BYTES_PER_SECOND = 1024 * 1024  # 估算上传时限用的最低速度
REQUEST_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Original(BaseModel, extra="forbid", strict=True):
    kind: Literal["file"]
    bytes: int = Field(gt=0, le=2**50)
    sha256: Digest


class Audio(Original):
    kind: Literal["audio.file"]
    format: str = Field(pattern=r"^[a-z0-9]{1,8}$")


class MaterialBundle(Original):
    kind: Literal["material.bundle"]


class Options(BaseModel, extra="forbid"):
    subtitles: StrictBool = False


class Intent(BaseModel, extra="forbid", strict=True):
    operation: Literal["inbox.store", "audio.transcribe", "meeting.minutes"]
    major: int = Field(ge=1, le=1)
    offer_revision: Digest
    options: Options
    delivery_target: Identifier

    @model_validator(mode="after")
    def check_options(self):
        if self.operation == "inbox.store" and self.options.model_fields_set:
            raise ValueError
        return self


class Plan(Intent):
    input: Original | Audio

    @model_validator(mode="after")
    def check_kind(self):
        if (self.operation != "inbox.store") != isinstance(self.input, Audio):
            raise ValueError
        return self


class SummaryOptions(BaseModel, extra="forbid", strict=True):
    type: summary.SummaryType | None = None


class SummaryIntent(BaseModel, extra="forbid", strict=True):
    operation: Literal["text.summarize"]
    major: int = Field(ge=1, le=1)
    offer_revision: Digest
    delivery_target: Identifier
    options: SummaryOptions

    def payload(self):
        return json.dumps({"options": self.options.model_dump()}, sort_keys=True)


class SummaryPlan(SummaryIntent):
    input: MaterialBundle


FileId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
RequestId = Annotated[str, Field(pattern=REQUEST_ID_PATTERN)]


class Uploaded(BaseModel, extra="forbid"):
    file_id: FileId


class Submission(Intent):
    input: Uploaded
    plan_id: FileId
    request_id: RequestId


class SummarySubmission(SummaryIntent):
    input: Uploaded
    plan_id: FileId
    request_id: RequestId


class InlineIntent(BaseModel, extra="forbid", strict=True):
    operation: Identifier
    major: int = Field(ge=1, le=1)
    offer_revision: Digest
    delivery_target: Identifier
    input: dict
    options: dict

    @model_validator(mode="after")
    def check_operation(self):
        if self.operation in operations.FILE_OPERATIONS or self.operation not in operations.BUILTINS:
            raise ValueError
        self.payload()
        return self

    def payload(self):
        return json.dumps({"input": self.input, "options": self.options}, sort_keys=True, allow_nan=False)


class InlineSubmission(InlineIntent):
    plan_id: FileId
    request_id: RequestId


PLAN_FORM = RootModel[Plan | SummaryPlan | InlineIntent]
SUBMISSION_FORM = RootModel[Submission | SummarySubmission | InlineSubmission]


class Retry(BaseModel, extra="forbid", strict=True):
    attempt: int = Field(gt=0)


def upload_seconds(size):
    """上传时限与确认有效期分开，按最低速度估算并留出固定余量。"""
    return PLAN_SECONDS + size // UPLOAD_BYTES_PER_SECOND


class Confirmation(BaseModel, extra="forbid"):
    approved: StrictBool
    plan_digest: Digest


class InboxRoute(APIRoute):
    """限定错误映射的范围，不改变其他协议的异常处理。"""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def guarded(request):
            try:
                return await handle(request)
            except Rejected as exc:
                return JSONResponse({"code": exc.code, "retryable": isinstance(exc, nas.ArchiveUnavailable)},
                                    status_code=exc.status)
            except ClientDisconnect:
                return JSONResponse({"code": "DISCONNECTED", "retryable": False}, status_code=400)
            except (OSError, sqlite3.Error) as exc:
                if (getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
                        or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL):
                    return JSONResponse({"code": "INSUFFICIENT_STORAGE", "retryable": False}, status_code=507)
                return JSONResponse({"code": "STORAGE_UNAVAILABLE", "retryable": False}, status_code=503)

        return guarded


class Inbox:
    def __init__(self, identities, path):
        self.files = InboxFiles(path)
        self.store = identities
        self.guard = CredentialGuard()
        self.notifications = notify.ManagedNotifications(self)
        with identities.transaction() as db:
            self.archive_blocked = False
            try:
                self.webdav = WebDAV.load()
                if self.webdav and not self.guard.independent_token(
                        self.webdav.password.strip(), "HOME_WEBDAV_PASSWORD", db=db):
                    raise ValueError
            except ValueError:
                self.webdav = None
                self.archive_blocked = True
                logging.getLogger(__name__).warning("WebDAV 配置无效，已暂停接收新录音")
            db.execute("""CREATE TABLE IF NOT EXISTS home_inbox_grants (
                app TEXT NOT NULL, target TEXT NOT NULL, epoch INTEGER NOT NULL, PRIMARY KEY(app, target))""")
            db.execute("""CREATE TABLE IF NOT EXISTS home_inbox_audit (
                revision INTEGER PRIMARY KEY, occurred_at REAL NOT NULL, actor TEXT NOT NULL,
                action TEXT NOT NULL, grant_digest TEXT NOT NULL)""")

            db.execute("""CREATE TABLE IF NOT EXISTS home_inbox_plans (
                plan_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, app TEXT NOT NULL, target TEXT NOT NULL,
                offer_revision TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
                expires REAL NOT NULL, digest TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
                upload_id TEXT, file_id TEXT UNIQUE, ready INTEGER NOT NULL DEFAULT 0,
                request_id TEXT, run_id TEXT UNIQUE, accepted_at REAL,
                UNIQUE(device_id, upload_id), UNIQUE(device_id, request_id))""")

            transcription.migrate(db)
            operations.migrate(db)
            existing = {column["name"] for column in db.execute("PRAGMA table_info(home_inbox_plans)")}
            for column, definition in (("operation", "TEXT NOT NULL DEFAULT 'inbox.store'"),
                                       ("archive_state", "TEXT"), ("payload", "TEXT"),
                                       ("format", "TEXT"), ("subtitles", "INTEGER NOT NULL DEFAULT 0")):
                if column not in existing:
                    db.execute(f"ALTER TABLE home_inbox_plans ADD COLUMN {column} {definition}")

            # 落盘后可能还未来得及标记 archiving。单进程启动时核验完整性，只清理残件。
            for row in db.execute("""SELECT * FROM home_inbox_plans
                    WHERE archive_state='writing' AND ready=0""").fetchall():
                try:
                    self.files.check(row)
                except FileNotFoundError:
                    pass
                except Rejected as exc:
                    if exc.code != "FILE_CHANGED":
                        raise
                    self.files.remove(row)
                else:
                    continue
                db.execute("""UPDATE home_inbox_plans SET file_id=NULL, archive_state=NULL
                            WHERE plan_id=?""", (row["plan_id"],))
            db.execute("""UPDATE home_inbox_plans SET archive_state='retry'
                        WHERE archive_state IN ('writing','archiving') AND ready=0""")
            db.execute("""CREATE INDEX IF NOT EXISTS inbox_expiry ON home_inbox_plans(expires)
                WHERE run_id IS NULL""")
            db.execute("""CREATE INDEX IF NOT EXISTS inbox_uploads ON home_inbox_plans(size)
                WHERE file_id IS NOT NULL AND ready=0""")

    def cleanup(self):
        """只处理未收件的记录。文件删除失败保留记录，下轮重试。"""
        with self.store.transaction() as db:
            now = time.time()
            rows = db.execute("""SELECT * FROM home_inbox_plans WHERE run_id IS NULL
                AND expires<=? AND file_id IS NOT NULL
                AND coalesce(archive_state,'') NOT IN ('writing','archiving')""", (now,)).fetchall()
            for row in rows:
                self.files.remove(row)
                db.execute("UPDATE home_inbox_plans SET file_id=NULL WHERE plan_id=?", (row["plan_id"],))
            db.execute("DELETE FROM home_inbox_plans WHERE run_id IS NULL AND file_id IS NULL AND expires<=?", (now - 86400,))

    def sweep(self):
        try:
            self.cleanup()
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning("收件箱暂存清理失败，请核对存储")

    def manage(self, token, action=None, change=None):
        with self.store.transaction(write=change is not None) as db:
            if not is_current_admin(db, token):
                raise Rejected(401, "UNAUTHORIZED")
            revision = db.execute("SELECT coalesce(max(revision), 0) FROM home_inbox_audit").fetchone()[0]
            if change:
                scope = (change.app, change.target)
                if self.guard.matches(db, *scope):
                    raise Rejected(400, "INVALID_CHANGE")
                if change.revision != revision:
                    raise Rejected(409, "GRANT_CONFLICT")
                revision += 1
                if action == "grant":
                    changed = db.execute("INSERT OR IGNORE INTO home_inbox_grants VALUES (?, ?, ?)",
                                         (*scope, revision))
                else:
                    changed = db.execute("DELETE FROM home_inbox_grants WHERE app=? AND target=?", scope)
                if changed.rowcount != 1:
                    raise Rejected(409, "GRANT_CONFLICT")
                db.execute("INSERT INTO home_inbox_audit VALUES (?, ?, 'admin', ?, ?)",
                           (revision, time.time(), action, _version(*scope)))
            rows = db.execute("SELECT app, target FROM home_inbox_grants ORDER BY app, target")
            return {"revision": revision, "grants": [dict(row) for row in rows]}

    def offers(self, db, principal):
        rows = db.execute("SELECT target, epoch FROM home_inbox_grants WHERE app=? ORDER BY target",
                          (principal.app,))
        allowed = {target: epoch for target, epoch in rows if target in principal.targets}
        if not allowed:
            return []
        offer = {"id": "inbox.store", "major": 1, "title": "原样收件", "state": "ready",
                 "input": {"kind": "file", "max_bytes": MAX_BYTES}, "options": [],
                 "required_outputs": ["original"], "optional_outputs": [],
                 "data_use": [{"material": "file", "destination": DESTINATION}],
                 "delivery_targets": list(allowed), "approval": "per_run"}
        offer["offer_revision"] = _version(self.store.home_id, principal.device_id, principal.app,
                                           allowed, offer, RETENTION, PLAN_SECONDS)
        return [offer]

    def available(self, db, user):
        offers = self.catalog.voice_offers(db, user) + self.offers(db, user) + operations.offers(db, self, user)
        if self.archive_blocked:
            return [op for op in offers if op["id"] not in RECORDINGS]
        if dav := self.webdav:
            for op in offers:
                if op["id"] in RECORDINGS and op["state"] == "ready":
                    op["data_use"].append({"material": "audio", "destination": "家庭 NAS（录音原件）"})
                    op["offer_revision"] = _version(op, dav.url, dav.root, dav.user, dav.password)
        return offers

    def authorize(self, db, user, target, revision=None, operation="inbox.store"):
        if current_device(db, user.session_digest) != user:
            raise Rejected(401, "UNAUTHORIZED")
        offer = next((op for op in self.available(db, user) if op["id"] == operation), None)
        if (not offer and operation in operations.BUILTINS) or (offer and offer["state"] != "ready"):
            raise Rejected(409, "OFFER_CHANGED")
        if not offer or target not in offer["delivery_targets"]:
            raise Rejected()
        if revision is not None and revision != offer["offer_revision"]:
            raise Rejected(409, "OFFER_CHANGED")
        return offer

    def plan(self, user, form):
        with self.store.transaction() as db:
            offer = self.authorize(db, user, form.delivery_target, form.offer_revision, form.operation)
            inline = isinstance(form, InlineIntent)
            payload = form.payload() if isinstance(form, (InlineIntent, SummaryIntent)) else None
            if inline:
                if self.guard.matches(db, payload):
                    raise Rejected(400, "INVALID_REQUEST")
                operations.BUILTINS[form.operation].validate(form.input, form.options, offer)
                size, checksum, subtitles = 0, _version(payload), False
            else:
                size, checksum = form.input.bytes, form.input.sha256
                subtitles = getattr(form.options, "subtitles", False)
                if isinstance(form.input, Audio) and form.input.format not in registry.MEDIA_FORMATS:
                    raise Rejected(400, "UNSUPPORTED_FORMAT")
                if size > offer["input"]["max_bytes"]:
                    raise Rejected(400, "TOO_LARGE")
            pending = db.execute("""SELECT count(*) FROM home_inbox_plans
                WHERE device_id=? AND run_id IS NULL AND expires>?""", (user.device_id, time.time())).fetchone()[0]
            if pending >= 64:
                raise Rejected(429, "TOO_MANY_PLANS")
            self.files.ensure_capacity(db, size)
            result = {**form.model_dump(exclude_unset=True), "plan_id": uuid.uuid4().hex, "outputs": offer["required_outputs"],
                      "disclosures": offer["data_use"], "expires_in_seconds": PLAN_SECONDS, "retention": RETENTION}
            if inline and (disclose := getattr(operations.BUILTINS[form.operation], "disclosures", None)):
                result["disclosures"] = disclose(form.input, form.options, offer)
            if not inline:
                result["upload_seconds"] = upload_seconds(size)
            if subtitles:
                result["outputs"] += offer["optional_outputs"]
            result["plan_digest"] = _version(result)
            db.execute("""INSERT INTO home_inbox_plans
                (plan_id, device_id, app, target, offer_revision, size, sha256, expires, digest,
                 operation, format, subtitles, payload, ready) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (result["plan_id"], user.device_id, user.app, form.delivery_target, form.offer_revision,
                 size, checksum, time.time() + PLAN_SECONDS, result["plan_digest"],
                 form.operation, getattr(form.input, "format", None), subtitles, payload, inline))
            return result

    def node_interrupted(self, db, operation):
        """节点短暂失联不影响 home 收件。暂停、撤权和换模仍会中断。"""
        nodes = {"text.summarize": ("brew",), "meeting.minutes": ("beebox", "brew"), "audio.transcribe": ("beebox",)}
        states = [self.catalog.read(db, node) for node in nodes.get(operation, ())]
        return (any(s["health"] != "healthy" for s in states)
                and all(s["state"] == "approved" and not s.get("problem") for s in states))

    def checked_upload(self, db, user, plan_id):
        """接收过程可能长于会话有效期。会话只在开始时核对，之后核对设备、目标和授权仍然有效。"""
        row = db.execute("SELECT * FROM home_inbox_plans WHERE plan_id=? AND device_id=? AND app=?",
                         (plan_id, user.device_id, user.app)).fetchone()
        if not row or not transcription.device_allowed(db, row):
            raise Rejected()
        offer = next((op for op in self.available(db, user) if op["id"] == row["operation"]), None)
        if not offer or offer["state"] != "ready":
            if not self.node_interrupted(db, row["operation"]):
                raise Rejected() if not offer else Rejected(409, "OFFER_CHANGED")
        elif row["target"] not in offer["delivery_targets"]:
            raise Rejected()
        elif row["offer_revision"] != offer["offer_revision"]:
            raise Rejected(409, "OFFER_CHANGED")
        if row["expires"] <= time.time():
            raise Rejected(409, "PLAN_EXPIRED")
        return row

    def checked_plan(self, db, user, plan_id, *, purpose: Literal["confirm", "upload", "submit"]):
        row = db.execute("SELECT * FROM home_inbox_plans WHERE plan_id=? AND device_id=? AND app=?",
                         (plan_id, user.device_id, user.app)).fetchone()
        if not row:
            raise Rejected()
        if purpose == "submit" and row["run_id"]:
            # 已受理的回执按当前目标权限恢复，不受原计划有效期和目录版本限制。
            self.authorize_read(db, user, row)
            return row
        self.authorize(db, user, row["target"], row["offer_revision"], row["operation"])
        if row["expires"] <= time.time():
            raise Rejected(409, "PLAN_EXPIRED")
        if purpose != "confirm" and not row["confirmed"]:
            raise Rejected(403, "APPROVAL_REQUIRED")
        return row

    def confirm(self, user, form, plan_id):
        with self.store.transaction() as db:
            row = self.checked_plan(db, user, plan_id, purpose="confirm")
            if not form.approved or form.plan_digest != row["digest"]:
                raise Rejected(409, "APPROVAL_MISMATCH")
            db.execute("UPDATE home_inbox_plans SET confirmed=1 WHERE plan_id=?", (plan_id,))
            return {"state": "confirmed"}

    def reserve(self, user, plan_id, request_id):
        with self.store.transaction() as db:
            row = self.checked_plan(db, user, plan_id, purpose="upload")
            if row["operation"] in operations.BUILTINS and row["operation"] not in operations.FILE_OPERATIONS:
                raise Rejected(400, "INVALID_REQUEST")
            if self.guard.matches(db, request_id):
                raise Rejected(400, "INVALID_REQUEST")
            if row["upload_id"] is None:
                if db.execute("SELECT 1 FROM home_inbox_plans WHERE device_id=? AND upload_id=?",
                              (user.device_id, request_id)).fetchone():
                    raise Rejected(409, "REQUEST_CONFLICT")
            elif row["upload_id"] != request_id:
                raise Rejected(409, "REQUEST_CONFLICT")
            # 已确认的计划从开始上传起另计时限，不占用确认有效期。
            deadline = max(row["expires"], time.time() + upload_seconds(row["size"]))
            if row["file_id"]:
                if row["archive_state"] == "retry":
                    db.execute("UPDATE home_inbox_plans SET archive_state='archiving', expires=? WHERE plan_id=?",
                               (deadline, plan_id))
                    return dict(row) | {"expires": deadline}
                if not row["ready"]:
                    raise Rejected(409, "UPLOAD_IN_PROGRESS")
                return row
            self.files.ensure_capacity(db, row["size"])
            state = "writing" if self.webdav and row["operation"] in RECORDINGS else None
            return db.execute("""UPDATE home_inbox_plans SET upload_id=?, file_id=?, archive_state=?, expires=?
                WHERE plan_id=? RETURNING *""",
                (request_id, uuid.uuid4().hex, state, deadline, plan_id)).fetchone()

    def validate_stream(self, user, row):
        with self.store.transaction(write=False) as db:
            self.checked_upload(db, user, row["plan_id"])

    def finish(self, user, row):
        before = None
        if row["operation"] == "text.summarize" and not row["ready"]:
            summary.load(self, row)
        if row["archive_state"] in ("writing", "retry"):
            with self.store.transaction() as db:
                # 归档要写入并读回核对，与上传分开计时。
                db.execute("UPDATE home_inbox_plans SET archive_state='archiving', expires=max(expires,?) WHERE file_id=?",
                           (time.time() + 3 * upload_seconds(row["size"]), row["file_id"]))
            before = nas.save(self.webdav, self.files, row, lambda: self.validate_stream(user, row))
        with self.store.transaction() as db:
            current = self.checked_upload(db, user, row["plan_id"])
            if current["file_id"] != row["file_id"]:
                raise Rejected(409, "REQUEST_CONFLICT")
            if before is not None:
                self.files.recheck(row, before)
            # 收完后重新留出提交时间。
            db.execute("""UPDATE home_inbox_plans SET ready=1, archive_state=?, expires=? WHERE file_id=?""",
                       ("stored" if before else row["archive_state"], time.time() + PLAN_SECONDS, row["file_id"]))
            if not row["ready"]:
                self.files.ensure_capacity(db)
            return JSONResponse({"file_id": row["file_id"]}, status_code=201)

    def abort(self, row):
        with self.store.transaction() as db:
            if db.execute("""UPDATE home_inbox_plans SET archive_state='retry'
                    WHERE file_id=? AND archive_state='archiving'""", (row["file_id"],)).rowcount:
                return
            if db.execute("""UPDATE home_inbox_plans SET file_id=NULL, archive_state=NULL
                WHERE file_id=? AND ready=0""", (row["file_id"],)).rowcount:
                self.files.remove(row)

    def authorize_read(self, db, user, row):
        if row["operation"] != "inbox.store":
            transcription.authorize_read(db, user, row)
        else:
            self.authorize(db, user, row["target"])

    @staticmethod
    def receipt(db, row):
        result = {"run_id": row["run_id"], "status": "succeeded", "status_url": f"/v1/runs/{row['run_id']}"}
        if row["operation"] in ("audio.transcribe", "meeting.minutes"):
            result.update(transcription.progress(db, row))
        elif row["operation"] in operations.BUILTINS:
            result.update(operations.BUILTINS[row["operation"]].progress(db, row))
        return result

    def allow_submit(self, user):
        with self.store.transaction(write=False) as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            if (not any(op["state"] == "ready" for op in self.available(db, user))
                    and not db.execute("""SELECT 1 FROM home_inbox_plans
                        WHERE device_id=? AND operation!='inbox.store' AND run_id IS NOT NULL""",
                                       (user.device_id,)).fetchone()):
                raise Rejected(404, "NOT_FOUND")

    def submission(self, db, user, form):
        if self.guard.matches(db, form.request_id):
            raise Rejected(400, "INVALID_REQUEST")
        row = self.checked_plan(db, user, form.plan_id, purpose="submit")
        if isinstance(form, InlineSubmission):
            matches = row["payload"] == form.payload()
        elif isinstance(form, SummarySubmission):
            matches = row["file_id"] == form.input.file_id and row["payload"] == form.payload()
        else:
            matches = row["file_id"] == form.input.file_id and row["subtitles"] == form.options.subtitles
        if (form.operation != row["operation"] or not matches
                or not row["ready"] or row["target"] != form.delivery_target
                or row["offer_revision"] != form.offer_revision):
            raise Rejected(409, "REQUEST_CONFLICT")
        if row["run_id"]:
            if row["request_id"] != form.request_id:
                raise Rejected(409, "REQUEST_CONFLICT")
            return row
        if db.execute("SELECT 1 FROM home_inbox_plans WHERE device_id=? AND request_id=?",
                      (user.device_id, form.request_id)).fetchone():
            raise Rejected(409, "REQUEST_CONFLICT")
        return row

    def submit(self, user, form):
        with self.store.transaction(write=False) as db:
            row = self.submission(db, user, form)
            if row["run_id"]:
                return self.receipt(db, row)
        before = self.files.check(row) if row["file_id"] else None
        with self.store.transaction() as db:
            row = self.submission(db, user, form)
            if not row["run_id"]:
                self.files.ensure_capacity(db)
                if before is not None:
                    self.files.recheck(row, before)
                run_id = uuid.uuid4().hex
                self.store.bind_in(db, user, "run", run_id, target=row["target"])
                row = db.execute("""UPDATE home_inbox_plans SET request_id=?, run_id=?, accepted_at=?
                    WHERE plan_id=? RETURNING *""",
                    (form.request_id, run_id, time.time(), form.plan_id)).fetchone()
                if row["operation"] in ("audio.transcribe", "meeting.minutes"):
                    transcription.accept(db, self, run_id, row)
                    self.notifications.prepare(db, run_id)
                elif row["operation"] in operations.BUILTINS:
                    operations.accept(db, self, row)
                    operations.BUILTINS[row["operation"]].accept(db, self, row)
            return self.receipt(db, row)

    def control(self, user, retry, run_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM home_inbox_plans WHERE run_id=? AND device_id=?",
                             (run_id, user.device_id)).fetchone()
            if not row or row["operation"] == "inbox.store":
                raise Rejected()
            self.authorize_read(db, user, row)
            if row["payload"] is not None:
                if retry and not operations.authorized(db, self, row):
                    raise Rejected()
                operations.BUILTINS[row["operation"]].control(db, self, row, retry)
                return self.receipt(db, row)
        return transcription.control(user, retry, self, run_id)

    def recheck(self, user, run_id):
        """按原任务号只读核对。受理未知的步骤没有编号可查，保持原状。"""
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM home_inbox_plans WHERE run_id=? AND device_id=? AND app=?",
                             (run_id, user.device_id, user.app)).fetchone()
            if not row or row["operation"] == "inbox.store":
                raise Rejected()
            self.authorize_read(db, user, row)
            recovery.resume(db, run_id=run_id)
            return self.receipt(db, row)

    def status(self, user, run_id):
        with self.store.transaction(write=False) as db:
            row = db.execute("SELECT * FROM home_inbox_plans WHERE device_id=? AND app=? AND run_id=?",
                             (user.device_id, user.app, run_id)).fetchone()
            if not row:
                raise Rejected()
            self.authorize_read(db, user, row)
            return self.receipt(db, row)

    def lookup(self, user, request_id, *, runs=False):
        with self.store.transaction(write=False) as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            if runs:
                row = db.execute("""SELECT * FROM home_inbox_plans
                    WHERE device_id=? AND app=? AND request_id=?""",
                    (user.device_id, user.app, request_id)).fetchone()
                if not row:
                    return {"runs": []}
                self.authorize_read(db, user, row)
                return {"runs": [self.receipt(db, row)]}
            row = db.execute("""SELECT * FROM home_inbox_plans
                WHERE device_id=? AND app=? AND upload_id=?""", (user.device_id, user.app, request_id)).fetchone()
            if not row:
                return {"files": []}
            if row["operation"] == "audio.transcribe" or row["operation"] in operations.FILE_OPERATIONS:
                # 同一读事务已核对当前会话、原设备和应用。核对上传不依赖新派单权限。
                if row["target"] not in user.targets:
                    raise Rejected()
            else:
                self.authorize(db, user, row["target"], row["offer_revision"], row["operation"])
            if not row["run_id"] and row["expires"] <= time.time():
                return {"files": [{"status": "expired"}]}
            if not row["file_id"] or row["archive_state"] == "retry":
                return {"files": []}
            item = {"file_id": row["file_id"]} if row["ready"] else {"status": "uploading"}
            return {"files": [item]}


def identifier(values):
    if len(values) != 1 or not re.fullmatch(REQUEST_ID_PATTERN, values[0]):
        raise Rejected(400, "INVALID_REQUEST")
    return values[0]


async def empty_body(request):
    async for chunk in request.stream():
        if chunk:
            raise Rejected(400, "INVALID_REQUEST")


async def apply(request, model, action, *args):
    def invalid(status):
        raise Rejected(status, "INVALID_REQUEST")

    form = await read_form(request, model, invalid)
    if isinstance(form, RootModel):
        form = form.root
    return await run_in_threadpool(action, request.state.principal, form, *args)


@asynccontextmanager
async def lifespan(app):
    async def sweep():
        while True:
            await asyncio.sleep(60)
            await run_in_threadpool(app.state.inbox.sweep)

    await run_in_threadpool(app.state.inbox.sweep)
    await app.state.inbox.catalog.refresh()
    async with asyncio.TaskGroup() as group:
        registry = group.create_task(app.state.inbox.catalog.watch())
        notifications = group.create_task(app.state.inbox.notifications.serve())
        task = group.create_task(sweep())
        worker = group.create_task(transcription.serve(app.state.inbox))
        rechecks = group.create_task(recovery.serve(app.state.inbox))
        workers = [group.create_task(module.serve(app.state.inbox))
                   for name, module in operations.BUILTINS.items() if name != "meeting.minutes"]
        try:
            yield
        finally:
            notifications.cancel()
            task.cancel()
            worker.cancel()
            rechecks.cancel()
            for other in workers:
                other.cancel()
            registry.cancel()


def mount_inbox(admin_app, device_app, identities, path):
    inbox = Inbox(identities, path)
    admin = APIRouter(route_class=InboxRoute)
    device = APIRouter(route_class=InboxRoute)

    operations.mount(admin, inbox)

    @admin.get("/v1/inbox")
    def get_grants(request: Request):
        return inbox.manage(bearer(request))

    @admin.post("/v1/inbox/{action}")
    async def update_grants(request: Request, action: str):
        if action not in ("grant", "revoke"):
            raise Rejected(404, "UNKNOWN_ACTION")
        change = await read_form(request, Grant, invalid_change)
        if isinstance(change, JSONResponse):
            return change
        return await run_in_threadpool(inbox.manage, bearer(request), action, change)

    @device.post("/plans")
    async def plan(request: Request):
        return await apply(request, PLAN_FORM, inbox.plan)

    @device.post("/plans/{plan_id}/confirm")
    async def confirm(request: Request, plan_id: str):
        return await apply(request, Confirmation, inbox.confirm, plan_id)

    @device.post("/files")
    async def upload(request: Request):
        if request.headers.getlist("content-type") != ["application/octet-stream"]:
            raise Rejected(415, "BINARY_REQUIRED")
        plan_id = identifier(request.headers.getlist("x-plan-id"))
        request_id = identifier(request.headers.getlist("x-request-id"))
        user = request.state.principal
        row = await run_in_threadpool(inbox.reserve, user, plan_id, request_id)
        try:
            try:
                with fail_after(max(0, row["expires"] - time.time())):
                    await inbox.files.receive(request, row, lambda: inbox.validate_stream(user, row))
            except TimeoutError:
                raise Rejected(409, "PLAN_EXPIRED") from None
            return await run_in_threadpool(inbox.finish, user, row)
        except BaseException:
            if not row["ready"]:
                with CancelScope(shield=True):
                    await run_in_threadpool(inbox.abort, row)
            raise

    @device.get("/files")
    def lookup(request: Request):
        return inbox.lookup(request.state.principal, identifier(request.query_params.getlist("request_id")))

    @device.post("/runs", status_code=202)
    async def submit(request: Request):
        await run_in_threadpool(inbox.allow_submit, request.state.principal)
        return await apply(request, SUBMISSION_FORM, inbox.submit)

    @device.get("/runs")
    def runs(request: Request):
        return inbox.lookup(request.state.principal, identifier(request.query_params.getlist("request_id")), runs=True)

    @device.get("/runs/{run_id}")
    def status(request: Request, run_id: str):
        return inbox.status(request.state.principal, run_id)

    @device.post("/runs/{run_id}/cancel", status_code=202)
    async def cancel(request: Request, run_id: str):
        if request.query_params:
            raise Rejected(400, "INVALID_REQUEST")
        await empty_body(request)
        return await run_in_threadpool(inbox.control, request.state.principal, None, run_id)

    @device.post("/runs/{run_id}/recheck", status_code=202)
    async def recheck(request: Request, run_id: str):
        if request.query_params:
            raise Rejected(400, "INVALID_REQUEST")
        await empty_body(request)
        return await run_in_threadpool(inbox.recheck, request.state.principal, run_id)

    @device.post("/runs/{run_id}/retry", status_code=202)
    async def retry(request: Request, run_id: str):
        if request.query_params:
            raise Rejected(400, "INVALID_REQUEST")
        return await apply(request, Retry, inbox.control, run_id)

    admin_app.include_router(admin)
    device_app.include_router(device)
    return inbox
