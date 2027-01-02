"""固定的单文件转写模板。与旧流水线及清理任务完全隔离。"""

import asyncio
import logging
import sqlite3
import time
import uuid

import httpx
from fastapi.concurrency import run_in_threadpool

from . import article, minutes, node_access, node_progress, operations, registry, voice_node
from .identity import current_device, parse_device_targets
from .inbox_files import Rejected


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_transcription_runs (
        run_id TEXT PRIMARY KEY, node TEXT NOT NULL, instance_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, declaration TEXT NOT NULL, attempt INTEGER NOT NULL,
        cancel_requested_at REAL, grant_epoch INTEGER)""")
    if not any(col["name"] == "grant_epoch" for col in db.execute("PRAGMA table_info(home_transcription_runs)")):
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
    if plan["operation"] == "meeting.minutes":
        operations.accept(db, inbox, plan)
    db.execute("""INSERT INTO home_transcription_runs
        (run_id, node, instance_id, fingerprint, declaration, attempt, grant_epoch)
        VALUES (?, 'beebox', ?, ?, ?, 1, ?)""",
        (run_id, catalog.slots["beebox"].instance, catalog.fingerprints["beebox"], voice["_manifest"]["version"], 0))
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
    return receipt | node_progress.view(db, row["run_id"], attempt["attempt"], receipt["status"])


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
        raise registry.NodeUnready
    return slot, voice


def authorized(inbox, db, row):
    """派单、重试和通知只认主槽的原实例、已批准的节点和未撤销的设备。"""
    if row["operation"] == "meeting.minutes":
        return operations.authorized(db, inbox, row)
    _, voice = original_connection(inbox.catalog, db, row, "beebox")
    return (voice["state"] == "approved" and voice["health"] != "failed" and "_manifest" in voice
            and device_allowed(db, row))


def device_allowed(db, row):
    device = db.execute("""SELECT targets FROM home_devices d
        WHERE d.device_id=? AND app=? AND d.expires_at>?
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
            update(db, row, "waiting", reason="node_unverified", file_ref=file_ref)
            return False
        if row["operation"] == "meeting.minutes":
            operations.adopt(db, inbox, row)
        update(db, row, "dispatching", file_ref=file_ref)
        return True


async def process(inbox, row):
    if row["state"] == "dispatching" and (row["step"] == "summary" or not row["job_id"]):
        raise voice_node.Unverified  # 上次进程在提交途中中断，由 pause 续接。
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
        raise registry.NodeUnready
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
            await inbox.catalog.verify_voice(client, slot, writing=True)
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
            if file_ref := row["file_ref"]:
                # 录音已经传到节点，只差建单。先看上次断线前有没有建成。
                if known := await voice_node.find_job(client, voice_node.known_jobs(inbox),
                                                      lambda job: job["source"].get("file_id") == file_ref):
                    await run_in_threadpool(record, inbox, row, "running", job_id=known)
                    return
                if not await run_in_threadpool(dispatch, inbox, row, "pending"):
                    return
            else:
                with inbox.files.open_checked(row) as stream:
                    await run_in_threadpool(inbox.files.verify, row, stream)
                    if not await run_in_threadpool(dispatch, inbox, row, "pending"):
                        return
                    file_ref = await voice_node.upload(client, stream, row)
                await inbox.catalog.verify_voice(client, slot, writing=True)
                if not await run_in_threadpool(dispatch, inbox, row, "dispatching", file_ref=file_ref):
                    return
            job_id = await voice_node.create(client, file_ref)
            await run_in_threadpool(record, inbox, row, "running", job_id=job_id)
            return
        job = await voice_node.read_job(client, row)
        if job.status == "running":
            await run_in_threadpool(node_progress.note, inbox, row, job.job)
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


def insert(db, row, *, file_ref=None, job_id=None, delay=0):
    db.execute("UPDATE home_transcription_runs SET attempt=attempt+1 WHERE run_id=?", (row["run_id"],))
    db.execute("""INSERT INTO home_transcription_attempts
        (run_id, attempt, step_request_id, state, file_ref, job_id, step, next_check) VALUES (?,?,?,'pending',?,?,?,?)""",
        (row["run_id"], row["attempt"] + 1, uuid.uuid4().hex, file_ref, job_id, row["step"], time.time() + delay))


def again(db, row):
    insert(db, row, file_ref=row["file_ref"], delay=article.RESEND_DELAY)


def pause(inbox, row, exc):
    article.pause(inbox, row, exc, table="home_transcription_attempts", active=active, update=update, again=again)


async def serve(inbox):
    while True:
        try:
            for row in await run_in_threadpool(due, inbox):
                try:
                    await process(inbox, row)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError,
                        voice_node.Unverified, Rejected, OSError) as exc:
                    await run_in_threadpool(pause, inbox, row, exc)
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
            remote = row["state"] == "dispatching" or (row["job_id"] and row["state"] in ("running", "waiting"))
            update(db, row, "cancelled", reason="remote_cancel_unavailable" if remote else None)
            return inbox.receipt(db, row)
        if retry.attempt != row["attempt"] or row["state"] != "failed" or not row["retryable"]:
            raise Rejected(409, "NOT_RETRYABLE")
        try:
            if not authorized(inbox, db, row):
                raise Rejected()
        except voice_node.Unverified:
            raise Rejected() from None
        fresh = row["reason"] in article.FRESH
        insert(db, row, file_ref=None if row["reason"] == "result_invalid" else row["file_ref"], job_id=None if fresh else row["job_id"])
        return inbox.receipt(db, row)
