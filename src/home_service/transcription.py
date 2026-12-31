"""固定的单文件转写模板。与旧流水线及清理任务完全隔离。"""

import asyncio
import logging
import sqlite3
import time
import uuid

import httpx
from fastapi.concurrency import run_in_threadpool

from . import minutes, node_access, operations, voice_node
from .identity import current_device, parse_device_targets
from .inbox_files import Rejected


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_transcription_runs (
        run_id TEXT PRIMARY KEY, node TEXT NOT NULL, instance_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, declaration TEXT NOT NULL, attempt INTEGER NOT NULL,
        cancel_requested_at REAL, grant_epoch INTEGER)""")
    if not any(col["name"] == "grant_epoch" for col in db.execute("PRAGMA table_info(home_transcription_runs)")):
        # 不把今天的授权倒填到旧运行。已有编号仍可查，不凭缺失的代次发起写操作。
        db.execute("ALTER TABLE home_transcription_runs ADD COLUMN grant_epoch INTEGER")
    db.execute("""CREATE TABLE IF NOT EXISTS home_transcription_attempts (
        run_id TEXT NOT NULL, attempt INTEGER NOT NULL, step_request_id TEXT UNIQUE NOT NULL,
        state TEXT NOT NULL, reason TEXT, retryable INTEGER NOT NULL DEFAULT 0,
        file_ref TEXT, job_id TEXT, next_check REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(run_id, attempt))""")
    if not any(col["name"] == "step" for col in db.execute("PRAGMA table_info(home_transcription_attempts)")):
        db.execute("ALTER TABLE home_transcription_attempts ADD COLUMN step TEXT NOT NULL DEFAULT 'transcription'")
    db.execute("""CREATE INDEX IF NOT EXISTS home_transcription_due
        ON home_transcription_attempts(next_check) WHERE state IN ('pending','running','dispatching')""")
    db.execute("""CREATE TABLE IF NOT EXISTS home_transcription_outputs (
        run_id TEXT NOT NULL, role TEXT NOT NULL, content BLOB NOT NULL, PRIMARY KEY(run_id, role))""")


def accept(db, inbox, run_id, plan):
    catalog = inbox.catalog
    voice = catalog.read(db, "beebox")
    epoch = (operations.accept(db, inbox, plan) if plan["operation"] == "meeting.minutes"
             else catalog.voice_grant_epoch(voice, plan["app"], plan["target"]))
    if epoch is None:
        raise Rejected()
    db.execute("""INSERT INTO home_transcription_runs
        (run_id, node, instance_id, fingerprint, declaration, attempt, grant_epoch)
        VALUES (?, 'beebox', ?, ?, ?, 1, ?)""",
        (run_id, catalog.slots["beebox"].instance, catalog.fingerprints["beebox"], voice["_manifest"]["version"], epoch))
    db.execute("""INSERT INTO home_transcription_attempts (run_id, attempt, step_request_id, state)
        VALUES (?, 1, ?, 'pending')""", (run_id, uuid.uuid4().hex))


def authorize_read(db, user, row):
    if current_device(db, user.session_digest) != user:
        raise Rejected(401, "UNAUTHORIZED")
    if (row["target"] not in user.targets or row["app"] != user.app or not db.execute(
            """SELECT 1 FROM home_resource_owners WHERE kind='run' AND resource_id=?
               AND device_id=? AND target=?""", (row["run_id"], user.device_id, row["target"])).fetchone()):
        raise Rejected()


def progress(db, row):
    attempt = db.execute("""SELECT * FROM home_transcription_runs
        JOIN home_transcription_attempts USING(run_id, attempt) WHERE run_id=?""", (row["run_id"],)).fetchone()
    state = attempt["state"]
    receipt = {"status": {"pending": "queued", "dispatching": "running"}.get(state, state),
               "attempt": attempt["attempt"], "retryable": bool(attempt["retryable"])}
    if row["operation"] == "meeting.minutes":
        receipt["step"] = attempt["step"]
    if state == "succeeded" and row["subtitles"] and not db.execute(
            "SELECT 1 FROM home_transcription_outputs WHERE run_id=? AND role='subtitles.srt'",
            (row["run_id"],)).fetchone():
        receipt["missing"] = ["subtitles.srt"]
    if attempt["cancel_requested_at"] is not None:
        receipt["cancel_requested_at"] = attempt["cancel_requested_at"]
    if attempt["reason"]:
        receipt["reason"] = attempt["reason"]
    if receipt["status"] in ("queued", "running"):
        receipt["poll_after_seconds"] = 3
    return receipt


def outputs(db, run_id):
    """供交付在同一事务中读取已封存的转写产物。"""
    return dict(db.execute("SELECT role, content FROM home_transcription_outputs WHERE run_id=?", (run_id,)))


_ACTIVE = """SELECT * FROM home_transcription_attempts a JOIN home_transcription_runs USING(run_id, attempt)
             JOIN home_inbox_plans USING(run_id) WHERE a.state IN ('pending','running','dispatching')"""


def active(db, row):
    return db.execute(_ACTIVE + " AND run_id=? AND attempt=?", (row["run_id"], row["attempt"])).fetchone()


def due(inbox):
    with inbox.store.transaction(write=False) as db:
        return db.execute(_ACTIVE + " AND next_check<=? ORDER BY next_check LIMIT 16", (time.time(),)).fetchall()


def update(db, row, state, *, reason=None, retryable=False, file_ref=None, job_id=None, delay=0, failures=0):
    db.execute("""UPDATE home_transcription_attempts SET state=?, reason=?, retryable=?, next_check=?, failures=?,
                  file_ref=coalesce(?,file_ref), job_id=coalesce(?,job_id) WHERE run_id=? AND attempt=?""",
               (state, reason, retryable, time.time() + delay, failures, file_ref, job_id, row["run_id"], row["attempt"]))


def record(inbox, row, state, *, files=None, **fields):
    with inbox.store.transaction() as db:
        if not active(db, row):
            # 取消后只保留迟到的受理证据，不能覆盖取消状态或发布产物。
            if job_id := fields.get("job_id"):
                db.execute("""UPDATE home_transcription_attempts SET job_id=?
                              WHERE run_id=? AND attempt=? AND job_id IS NULL""",
                           (job_id, row["run_id"], row["attempt"]))
            return
        if files:
            db.executemany("INSERT INTO home_transcription_outputs VALUES(?,?,?)",
                           [(row["run_id"], role, data) for role, data in files.items()])
            if row["operation"] == "meeting.minutes" and row["step"] == "transcription":
                minutes.checkpoint(db, row["run_id"], files["transcript.md"])
                update(db, row, "succeeded")
                db.execute("UPDATE home_transcription_runs SET attempt=attempt+1 WHERE run_id=?", (row["run_id"],))
                db.execute("""INSERT INTO home_transcription_attempts
                    (run_id, attempt, step, step_request_id, state) VALUES (?, ?, 'summary', ?, 'pending')""",
                    (row["run_id"], row["attempt"] + 1, uuid.uuid4().hex))
                return
            if row["step"] == "summary":
                minutes.transcript(db, row["run_id"])
                saved = outputs(db, row["run_id"])
                media = {role: "application/x-subrip" if role == "subtitles.srt" else "text/markdown"
                         for role in saved}
                missing = ["subtitles.srt"] if row["subtitles"] and "subtitles.srt" not in saved else []
                inbox.deliveries.publish(db, row, saved, media, {"kind": "audio.file", "file_id": row["file_id"]},
                                         missing)
            else:
                inbox.deliveries.seal(db, row, files, time.time())
            inbox.notifications.enqueue(db, row["run_id"])
        update(db, row, state, **fields)


def attempt_slot(inbox, db, row):
    """只有已受理的尝试可以按原编号从排空槽读回。"""
    catalog = inbox.catalog
    node = "beebox"
    if (row["job_id"] and row["state"] in ("running", "dispatching")
            and row["fingerprint"] != catalog.fingerprints[node] and "beebox_drain" in catalog.slots):
        node = "beebox_drain"
    slot, _ = original_connection(catalog, db, row, node)
    return slot


def original_connection(catalog, db, row, node):
    voice = catalog.read(db, node)
    slot = catalog.slots[node]
    if (row["node"] != "beebox" or not slot or slot.instance != row["instance_id"]
            or row["fingerprint"] != catalog.fingerprints[node]
            or voice["state"] not in ("pending", "approved", "paused", "draining")):
        raise voice_node.Unverified
    return slot, voice


def authorized(inbox, db, row):
    """派单、重试和通知只认主槽的原实例及连续授权。"""
    if row["operation"] == "meeting.minutes":
        return operations.authorized(db, inbox, row)
    _, voice = original_connection(inbox.catalog, db, row, "beebox")
    if (voice.get("_manifest", {}).get("version") != row["declaration"]
            or voice["health"] == "failed"):
        return False
    epoch = inbox.catalog.voice_grant_epoch(voice, row["app"], row["target"])
    return epoch is not None and epoch == row["grant_epoch"] and device_allowed(db, row)


def device_allowed(db, row):
    device = db.execute("""SELECT targets FROM home_devices d LEFT JOIN home_installations i USING(device_id)
        WHERE d.device_id=? AND app=? AND d.expires_at>0 AND coalesce(i.refresh_until,d.expires_at)>?
        AND NOT EXISTS (SELECT 1 FROM home_revocations WHERE device_id=d.device_id)""",
        (row["device_id"], row["app"], time.time())).fetchone()
    targets = parse_device_targets(device["targets"]) if device else None
    return targets is not None and row["target"] in targets


def dispatch(inbox, row, expected, *, file_ref=None):
    """提交意图和权限检查同事务。远程 I/O 始终在事务外。"""
    with inbox.store.transaction() as db:
        current = active(db, row)
        if not current or current["state"] != expected:
            return False
        if not authorized(inbox, db, row):
            update(db, row, "waiting", reason="approval_required", file_ref=file_ref)
            return False
        update(db, row, "dispatching", file_ref=file_ref)
        return True


async def process(inbox, row):
    # 摘要重试沿用旧号，旧号仍报失败不能证明这次重试未受理。
    if row["state"] == "dispatching" and (row["step"] == "summary" or not row["job_id"]):
        await run_in_threadpool(record, inbox, row, "waiting", reason="submission_unknown")
        return
    with inbox.store.transaction(write=False) as db:
        if not active(db, row):
            return
        if row["step"] == "summary":
            if row["state"] == "pending" and not authorized(inbox, db, row):
                slot = None
            else:
                slot = operations.brew_slot(db, inbox, row)
        else:
            slot = attempt_slot(inbox, db, row)
    if not slot:
        await run_in_threadpool(record, inbox, row, "waiting", reason="approval_required")
        return
    if row["step"] == "summary":
        await minutes.process(inbox, row, slot)
        return
    if row["operation"] == "meeting.minutes" and row["state"] == "pending":
        # 收件到实际派发之间可能改模，先于发出任何音频复核，不读取已完成步骤。
        with inbox.store.transaction(write=False) as db:
            brew = operations.brew_slot(db, inbox, row)
        async with node_access.connect(brew, on_denied=inbox.catalog.business_denied) as client:
            await inbox.catalog.verify_brew(client, brew, writing=True)
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        if row["state"] == "pending":
            if (await inbox.catalog.verify_voice(client, slot, writing=True))["version"] != row["declaration"]:
                raise voice_node.Unverified
        else:
            # 已拿到原任务号只读回，不因能力撤回而把它交给其他实例或重新派单。
            await inbox.catalog.verify_voice(client, slot, writing=False)
        if row["state"] == "pending" and row["job_id"]:
            job = await voice_node.read_job(client, row)
            if job.status == "failed" and job.retryable:
                if not await run_in_threadpool(dispatch, inbox, row, "pending"):
                    return
                await voice_node.read_job(client, row, retry=True)
            await run_in_threadpool(record, inbox, row, "running")
            return
        if row["state"] == "pending":
            with inbox.files.open_checked(row) as stream:
                await run_in_threadpool(inbox.files.verify, row, stream)
                if not await run_in_threadpool(dispatch, inbox, row, "pending"):
                    return
                file_ref = await voice_node.upload(client, stream, row)
            if (await inbox.catalog.verify_voice(client, slot, writing=True))["version"] != row["declaration"]:
                raise voice_node.Unverified
            if not await run_in_threadpool(dispatch, inbox, row, "dispatching", file_ref=file_ref):
                return
            job_id = await voice_node.create(client, file_ref)
            await run_in_threadpool(record, inbox, row, "running", job_id=job_id)
            return
        job = await voice_node.read_job(client, row)
        if job.status == "running":
            await run_in_threadpool(record, inbox, row, "running", delay=3)
        elif job.status == "failed":
            await run_in_threadpool(record, inbox, row, "failed", reason="transcription_failed",
                                    retryable=job.retryable)
        elif job.status == "cancelled":
            await run_in_threadpool(record, inbox, row, "cancelled")
        elif job.status == "succeeded":
            def still_active():
                with inbox.store.transaction(write=False) as db:
                    if not active(db, row):
                        raise Rejected()
                    attempt_slot(inbox, db, row)

            files = await voice_node.export(client, row, still_active)
            await run_in_threadpool(record, inbox, row, "succeeded", files=files)
        else:
            raise voice_node.Unverified


def pause(inbox, row, transient):
    with inbox.store.transaction() as db:
        current = active(db, row)
        if not current:
            return
        if current["state"] == "dispatching" and current["step"] == "summary":
            update(db, current, "waiting", reason="submission_unknown")
            return
        if transient and current["job_id"] and current["failures"] < 4:
            failures = current["failures"]
            # 重试前的探测仍是 pending。已写派单意图的任务只能按原号读回。
            update(db, current, current["state"], delay=2 ** failures, failures=failures + 1)
            return
        if current["state"] == "dispatching" and not current["job_id"]:
            reason = "submission_unknown"
        else:
            reason = "node_unverified"
        update(db, current, "waiting", reason=reason)


async def serve(inbox):
    while True:
        try:
            for row in await run_in_threadpool(due, inbox):
                try:
                    await process(inbox, row)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError,
                        voice_node.Unverified, Rejected, OSError) as exc:
                    transient = isinstance(exc, (httpx.TransportError, voice_node.TemporaryRead))
                    await run_in_threadpool(pause, inbox, row, transient)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("托管转写状态存储异常，请核对")
        await asyncio.sleep(.25)


def control(user, retry, inbox, run_id):
    with inbox.store.transaction() as db:
        row = db.execute("""SELECT * FROM home_inbox_plans JOIN home_transcription_runs USING(run_id)
                            JOIN home_transcription_attempts USING(run_id,attempt)
                            WHERE run_id=? AND device_id=?""", (run_id, user.device_id)).fetchone()
        if not row:
            raise Rejected()
        authorize_read(db, user, row)
        if retry is None:
            if row["cancel_requested_at"] is not None or row["state"] == "cancelled":
                return inbox.receipt(db, row)
            if row["state"] == "succeeded":
                raise Rejected(409, "ALREADY_COMPLETED")
            db.execute("UPDATE home_transcription_runs SET cancel_requested_at=? WHERE run_id=?",
                       (time.time(), run_id))
            if row["state"] == "failed" or row["state"] == "pending":
                update(db, row, "cancelled")
            elif (row["job_id"] or row["file_ref"] or row["reason"] == "submission_unknown"
                  or (row["step"] == "summary" and row["state"] == "dispatching")):
                update(db, row, "waiting", reason="remote_cancel_unavailable")
            else:
                update(db, row, "cancelled", reason="upload_may_have_completed")
            return inbox.receipt(db, row)
        if retry.attempt != row["attempt"] or row["state"] != "failed" or not row["retryable"]:
            raise Rejected(409, "NOT_RETRYABLE")
        try:
            if not authorized(inbox, db, row):
                raise Rejected()
        except voice_node.Unverified:
            raise Rejected() from None
        db.execute("UPDATE home_transcription_runs SET attempt=attempt+1 WHERE run_id=?", (run_id,))
        db.execute("""INSERT INTO home_transcription_attempts
            (run_id, attempt, step_request_id, state, file_ref, job_id, step) VALUES (?, ?, ?, 'pending', ?, ?, ?)""",
            (run_id, row["attempt"] + 1, uuid.uuid4().hex, row["file_ref"], row["job_id"], row["step"]))
        return inbox.receipt(db, row)
