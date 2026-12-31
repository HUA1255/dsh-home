"""会议纪要。语音阶段复用托管转写，摘要只接收已核验的文字稿。"""

import hashlib
import re
import time

from fastapi.concurrency import run_in_threadpool

from . import node_access
from .inbox_files import Rejected
from .registry import MEDIA_FORMATS, Unverified, check_read


VERSION = 1
CAPABILITIES = ("text.summarize",)
VOICE = True
PRIMARY = "transcript.md"


def offer(caps):
    return {"title": "会议纪要", "input": {"kind": "audio.file", "formats": list(MEDIA_FORMATS)},
            "options": [{"id": "subtitles", "type": "boolean", "default": False}],
            "required_outputs": [PRIMARY, "summary.md"], "optional_outputs": ["subtitles.srt"],
            "data_use": [{"material": "audio", "destination": "家庭语音服务"},
                         {"material": PRIMARY, "destination": "OpenCode Go / " + caps["text.summarize"]["model"]}]}


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_minutes_transcripts (
        run_id TEXT PRIMARY KEY, size INTEGER NOT NULL, sha256 TEXT NOT NULL, completed_at INTEGER NOT NULL)""")


def checkpoint(db, run_id, content):
    db.execute("INSERT INTO home_minutes_transcripts VALUES (?,?,?,?)",
               (run_id, len(content), hashlib.sha256(content).hexdigest(), int(time.time())))


def transcript(db, run_id):
    saved = db.execute("""SELECT * FROM home_minutes_transcripts
        JOIN home_transcription_outputs USING(run_id) WHERE run_id=? AND role='transcript.md'""",
        (run_id,)).fetchone()
    if not saved:
        raise Rejected()
    if len(saved["content"]) != saved["size"] or hashlib.sha256(saved["content"]).hexdigest() != saved["sha256"]:
        raise Rejected(409, "FILE_CHANGED")
    return saved


def checked_job(response, *, expected=None, created=False):
    if response.status_code != (201 if created else 200):
        raise Unverified
    job = response.json()
    if (job["kind"] != "summary" or not isinstance(job["id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job["id"])
            or (expected is not None and job["id"] != expected)
            or job["status"] not in ("queued", "running", "failed", "succeeded", "cancelled")
            or type(job["retryable"]) is not bool):
        raise Unverified
    return job


def checked_summary(response, job_id):
    if response.status_code != 200:
        raise Unverified
    body = response.json()
    if (body["job_id"] != job_id or body["kind"] != "summary" or body["status"] != "succeeded"
            or body["result"]["type"] != "会议"):
        raise Unverified
    text = body["result"]["markdown"]
    if not isinstance(text, str) or not text.strip():
        raise Unverified
    return text.encode("utf-8")


def destination_mismatch(inbox, row):
    from . import operations, transcription

    with inbox.store.transaction() as db:
        operations.invalidate_destination(db, inbox, row, "text.summarize")
        if transcription.active(db, row):
            transcription.update(db, row, "waiting", reason="approval_required")


async def process(inbox, row, slot):
    from . import operations, transcription

    job_id = row["job_id"]
    if job_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise Unverified
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        if job_id:
            await inbox.catalog.verify_brew(client, slot, writing=False)
            job = checked_job(check_read(await client.get(f"/v1/jobs/{job_id}")), expected=job_id)
            if job["status"] == "failed" and job.get("error_code") == "DESTINATION_MISMATCH":
                await run_in_threadpool(destination_mismatch, inbox, row)
                return
        elif row["state"] != "pending":
            raise Unverified

        if row["state"] == "pending":
            if job_id and (job["status"] != "failed" or not job["retryable"]):
                await run_in_threadpool(transcription.record, inbox, row, "running")
                return
            await inbox.catalog.verify_brew(client, slot, writing=True)
            with inbox.store.transaction(write=False) as db:
                headers = operations.model_headers(db, row, "text.summarize")
                if not job_id:
                    text = transcript(db, row["run_id"])["content"].decode("utf-8")
            if not await run_in_threadpool(transcription.dispatch, inbox, row, "pending"):
                return
            if job_id:
                response = await client.post(f"/v1/jobs/{job_id}/retry", headers=headers)
            else:
                payload = {"kind": "summary", "type": "会议",
                           "materials": [{"kind": "transcript", "content": text}]}
                response = await client.post("/v1/jobs", headers=headers, json=payload)
            if response.status_code == 412:
                await run_in_threadpool(destination_mismatch, inbox, row)
                return
            job = checked_job(response, expected=job_id, created=not job_id)
            await run_in_threadpool(transcription.record, inbox, row, "running", job_id=job["id"])
            return

        match job["status"]:
            case "queued" | "running":
                await run_in_threadpool(transcription.record, inbox, row, "running", delay=3)
            case "failed":
                await run_in_threadpool(transcription.record, inbox, row, "failed", reason="summary_failed",
                                        retryable=job["retryable"])
            case "cancelled":
                await run_in_threadpool(transcription.record, inbox, row, "cancelled")
            case "succeeded":
                summary = checked_summary(check_read(await client.get(f"/v1/jobs/{job_id}/result")), job_id)
                await run_in_threadpool(transcription.record, inbox, row, "succeeded", files={"summary.md": summary})
