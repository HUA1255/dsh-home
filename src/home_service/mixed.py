"""混合链接。复用图文步骤，视频按独立尝试记录，汇合后只封存一份。"""

import asyncio
import json
import logging
import re
import sqlite3
import time
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi.concurrency import run_in_threadpool

from . import article, node_access, voice_node
from .inbox_files import Rejected
from .registry import Unverified, check_read
from .voice_node import body, checked_id

VERSION = 1
PRIMARY = "source.json"
CAPABILITIES = article.CAPABILITIES
VOICE = True
validate = article.validate
accept = article.accept


def offer(caps):
    if spec := article.offer(caps):
        spec.update(title="整理链接", required_outputs=[PRIMARY],
                    optional_outputs=["article.md", "transcript.md", "subtitles.srt"])
        spec["data_use"].append({"material": "media.direct", "destination": "家庭语音服务（媒体下载与本地转写）"})
        return spec


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_link_video (
        run_id TEXT, attempt INTEGER, request_key TEXT UNIQUE, step TEXT, state TEXT, source TEXT,
        job_id TEXT, reason TEXT, retryable INTEGER DEFAULT 0, next_check REAL DEFAULT 0,
        failures INTEGER DEFAULT 0, transcript BLOB, subtitles BLOB, PRIMARY KEY(run_id,attempt))""")


CURRENT = """SELECT v.*, p.payload, p.device_id, p.operation, p.app, p.target, p.offer_revision, a.resolved
    FROM home_link_video v JOIN home_inbox_plans p USING(run_id) JOIN home_article_runs a USING(run_id)
    WHERE v.attempt=(SELECT max(attempt) FROM home_link_video WHERE run_id=v.run_id)"""
ACTIVE = CURRENT + " AND v.state IN ('pending','dispatching','running','publishing') AND a.cancel_requested_at IS NULL"


def video(db, row):
    return db.execute(CURRENT + " AND v.run_id=?", (row["run_id"],)).fetchone()


def active(db, row):
    return db.execute(ACTIVE + " AND v.run_id=? AND v.attempt=?",
                      (row["run_id"], row["attempt"])).fetchone()


def enqueue(db, row, attempt, source, step="transcription", job_id=None, state="pending"):
    db.execute("""INSERT INTO home_link_video(run_id,attempt,request_key,step,state,source,job_id)
        VALUES(?,?,?,?,?,?,?)""", (row["run_id"], attempt, uuid.uuid4().hex, step, state, source, job_id))


def checked_page(url, result):
    identity = article.checked_page(url, result)
    # 展开页只能证明地址，不能证明解析器从多篇笔记里选中了哪篇视频。
    if (result["platform"] == "xiaohongshu" and result["kind"] in ("video", "mixed")
            and result.get("note_id") != identity):
        raise Unverified
    return identity


def direct(result):
    url = result["video_url"]
    media = urlsplit(url)
    site = result["platform"]
    host = media.netloc.lower()
    if (media.scheme not in ("http", "https") or not media.path.strip("/") or not url.isascii()
            or not url.isprintable() or " " in url or "\\" in url or "@" in host or ":" in host
            or not ((site == "x" and host == "video.twimg.com")
                    or (site == "xiaohongshu" and host.endswith(".xhscdn.com")))):
        raise Unverified
    source = dict(type="direct", url=url, platform=site, page_url=result["canonical_url"])
    for key in ("title", "author"):
        if result[key]:
            if not isinstance(result[key], str) or url in result[key]:
                raise Unverified
            source[key] = result[key]
    return source


def split(inbox, row, result):
    checked_page(json.loads(row["payload"])["input"]["url"], result)
    if result["platform"] == "x" and bool(result["images"]) != (result["kind"] == "mixed"):
        raise Unverified
    source = direct(result)
    with inbox.store.transaction() as db:
        if article.active(db, row):
            db.execute("UPDATE home_article_runs SET resolved=? WHERE run_id=?", (json.dumps(result), row["run_id"]))
            article.update(db, row, "succeeded")
            if result["kind"] == "mixed":
                article.enqueue(db, row["run_id"], row["attempt"] + 1, "collect")
            enqueue(db, row, 1, json.dumps(source))


def skipped(step, reason):
    return dict(status="skipped", step=step, attempt=0, retryable=False, reason=reason)


def progress(db, row):
    current = article.progress(db, row)
    if not (v := video(db, row)):
        result = dict(current, branches={})
        if current["step"] != "resolve":
            result["branches"] = {"article": current, "video": skipped("transcription", "no_video")}
        if current["status"] == "succeeded":
            result["step"] = "complete"
        return result
    status = {"pending": "queued", "dispatching": "running", "publishing": "running"}.get(v["state"], v["state"])
    speech = dict(status=status, step=v["step"], attempt=v["attempt"], retryable=bool(v["retryable"]))
    if v["reason"]:
        speech["reason"] = v["reason"]
    graphic = current if current["step"] != "resolve" else skipped("collect", "no_article")
    branches = dict(article=graphic, video=speech)
    # 先让独立分支跑完，再开放重试。避免以另一路过时的尝试号重试。
    order = ("running", "queued", "waiting", "cancelled", "failed", "succeeded", "skipped")
    selected = min(branches.values(), key=lambda entry: order.index(entry["status"]))
    result = dict(selected, branches=branches, attempt=current["attempt"] + v["attempt"])
    if current.get("cancel_requested_at"):
        result.update(cancel_requested_at=current["cancel_requested_at"], retryable=False)
    status = selected["status"]
    if status == "failed":
        result["retryable"] = all(b["retryable"] for b in branches.values() if b["status"] == "failed")
    if status in ("queued", "running"):
        result["poll_after_seconds"] = 3
    if status == "succeeded":
        result["step"] = "complete"
    return result


def control(db, inbox, row, retry):
    if not (v := video(db, row)):
        return article.control(db, inbox, row, retry)
    status = progress(db, row)
    if retry is None:
        if status["status"] == "succeeded":
            raise Rejected(409, "ALREADY_COMPLETED")
        if status.get("cancel_requested_at"):
            return
        if article.progress(db, row)["status"] != "succeeded":
            article.control(db, inbox, row, None)
        else:
            db.execute("UPDATE home_article_runs SET cancel_requested_at=? WHERE run_id=?", (time.time(), row["run_id"]))
        if v["state"] in ("dispatching", "running") or (v["job_id"] and v["reason"] == "read_interrupted"):
            update(db, v, "waiting", reason="remote_cancel_unavailable")
        elif v["state"] not in ("waiting", "succeeded"):
            update(db, v, "cancelled")
        return
    if status["status"] != "failed" or not status["retryable"] or status["attempt"] != retry.attempt:
        raise Rejected(409, "NOT_RETRYABLE")
    graphic = status["branches"]["article"]
    if graphic["status"] == "failed":
        article.control(db, inbox, row, retry.model_copy(update={"attempt": graphic["attempt"]}))
    if v["state"] == "failed":
        if v["reason"] == "media_expired":
            enqueue(db, row, v["attempt"] + 1, v["source"], "refresh")
        else:
            state = "running" if v["reason"] == "read_interrupted" else "pending"
            enqueue(db, row, v["attempt"] + 1, v["source"], v["step"], v["job_id"], state)


# 除结构化来源以外，还要拒绝上游在导出标题、作者或正文中回显临时地址。
MEDIA_URL = re.compile(rb"https?://(?:video[.]twimg[.]com|[a-z0-9._-]+[.]xhscdn[.]com)/", re.I)


def join(db, inbox, row):
    row = db.execute(article.CURRENT + " WHERE run_id=?", (row["run_id"],)).fetchone()
    if row["state"] != "succeeded":
        return
    original = json.loads(row["resolved"])
    if original["kind"] in ("video", "mixed"):
        v = video(db, row)
        if v["state"] != "succeeded":
            return
    url = json.loads(row["payload"])["input"]["url"]
    identity = checked_page(url, original)
    source = dict(kind="link.url", url=url, platform=original["platform"], canonical_url=original["canonical_url"],
                  work_id=identity, image_count=0, title=original.get("title") or "", author=original.get("author") or "",
                  published_at=article.published(original),
                  verified=True, content_kind=original["kind"], media_work_id=None, collection_url=None)
    files, media, missing = {}, {}, []
    if original["kind"] != "video":
        collection = json.loads(row["collection"])
        files, media = article.article_files(db, row, collection)
        source.update(collection["source"], collection_url=article.collect_url(url, original))
    if original["kind"] in ("mixed", "video"):
        if not v["job_id"] or not v["transcript"]:
            raise Unverified
        source["media_work_id"] = identity
        files["transcript.md"], media["transcript.md"] = v["transcript"], "text/markdown"
        if v["subtitles"]:
            files["subtitles.srt"], media["subtitles.srt"] = v["subtitles"], "application/x-subrip"
        else:
            missing.append("subtitles.srt")
    files[PRIMARY] = json.dumps(source, ensure_ascii=False).encode()
    media[PRIMARY] = "application/json"
    if any(MEDIA_URL.search(data) for role, data in files.items() if not media[role].startswith("image/")):
        raise Unverified
    inbox.files.ensure_capacity(db, sum(map(len, files.values())))
    inbox.deliveries.publish(db, row, files, media, source, missing)
    db.execute("DELETE FROM home_article_images WHERE run_id=?", (row["run_id"],))


def update(db, row, state, *, job_id=None, reason=None, retryable=False, delay=0, failures=0):
    db.execute("""UPDATE home_link_video SET state=?, job_id=coalesce(?,job_id), reason=?,
        retryable=?, next_check=?, failures=? WHERE run_id=? AND attempt=?""",
        (state, job_id, reason, retryable, time.time() + delay, failures, row["run_id"], row["attempt"]))


def record(inbox, row, state, **kwargs):
    with inbox.store.transaction() as db:
        if active(db, row):
            if (kwargs.get("job_id") and not row["job_id"]
                    and db.execute("SELECT 1 FROM home_link_video WHERE run_id=? AND job_id=?",
                                   (row["run_id"], kwargs["job_id"])).fetchone()):
                return update(db, row, "waiting", reason="node_unverified")
            update(db, row, state, **kwargs)
        elif kwargs.get("job_id"):
            db.execute("""UPDATE home_link_video SET job_id=? WHERE run_id=? AND attempt=? AND job_id IS NULL""",
                       (kwargs["job_id"], row["run_id"], row["attempt"]))


def dispatch(inbox, row):
    from . import operations

    with inbox.store.transaction() as db:
        current = active(db, row)
        if not current or current["state"] != "pending":
            return False
        if not operations.authorized(db, inbox, row):
            update(db, row, "waiting", reason="approval_required")
            return False
        update(db, row, "dispatching")
        return True


def check_source(row, job):
    source = json.loads(row["source"])
    if any(job["source"].get(k) != source[k] for k in ("type", "platform", "url", "page_url")):
        raise Unverified


def job_view(row, response, created=False):
    job = body(response, 201 if created else 200)
    check_source(row, job)
    if (job["kind"] != "transcription" or (row["job_id"] and job["id"] != row["job_id"])
            or job["status"] not in ("queued", "running", "succeeded", "cancelled", "failed")
            or type(job["retryable"]) is not bool):
        raise Unverified
    checked_id(job["id"])
    return job


async def verify_read(inbox, row, client, slot):
    await inbox.catalog.verify_voice(client, slot, writing=False)
    with inbox.store.transaction(write=False) as db:
        if not active(db, row):
            raise Unverified


async def exports(inbox, row, client, slot, path):
    await verify_read(inbox, row, client, slot)
    result = body(check_read(await client.get(path + "/result")))
    check_source(row, result)
    if result["job_id"] != row["job_id"] or result["status"] != "succeeded":
        raise Unverified
    empty = result["text"] == "" and result["segments"] == [] and result["paragraphs"] == []
    if not empty:
        voice_node.check_transcript(result)
    await verify_read(inbox, row, client, slot)
    md = check_read(await client.get(path + "/exports/md"))
    voice_node.check_export(md, "md", result)
    if MEDIA_URL.search(md.content):
        raise Unverified
    # 实例核验失败必须停止，不能当作缺少可选字幕。
    await verify_read(inbox, row, client, slot)
    if empty:
        # BeeBox 无可识别语音时只导出标题和空字幕。矛盾或缺失的导出不能作此判断。
        voice_node.check_export(check_read(await client.get(path + "/exports/srt")), "srt", result)
        return None
    try:
        srt = check_read(await client.get(path + "/exports/srt"))
        voice_node.check_export(srt, "srt", result)
    except (httpx.HTTPError, UnicodeDecodeError, Unverified):
        return md.content, None
    return md.content, srt.content


def complete(inbox, row, transcript, subtitles):
    with inbox.store.transaction() as db:
        if active(db, row):
            inbox.files.ensure_capacity(db, len(transcript) + len(subtitles or b""))
            db.execute("""UPDATE home_link_video SET transcript=?,subtitles=? WHERE run_id=? AND attempt=?""",
                       (transcript, subtitles, row["run_id"], row["attempt"]))
            # 先持久化已核验的导出。汇合时写满或重启只需读取本地副本。
            update(db, row, "publishing")


def publish(inbox, row):
    with inbox.store.transaction() as db:
        if active(db, row):
            update(db, row, "succeeded")
            join(db, inbox, row)


def expired(inbox, row):
    with inbox.store.transaction() as db:
        if not active(db, row):
            return
        update(db, row, "failed", reason="media_expired", retryable=True)
        if not db.execute("SELECT 1 FROM home_link_video WHERE run_id=? AND step='refresh'",
                          (row["run_id"],)).fetchone():
            enqueue(db, row, row["attempt"] + 1, row["source"], "refresh")


async def refresh(inbox, row):
    from . import operations

    url = json.loads(row["payload"])["input"]["url"]
    original = json.loads(row["resolved"])
    with inbox.store.transaction(write=False) as db:
        slot = operations.brew_slot(db, inbox, row)
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        await inbox.catalog.verify_brew(client, slot, writing=True)
        if not await run_in_threadpool(dispatch, inbox, row):
            return
        response = await client.post("/v1/resolve", json={"url": url})
    if node_access.site_restricted(response):
        return await run_in_threadpool(record, inbox, row, "failed", reason="site_restricted")
    if response.status_code in (401, 403):
        return await run_in_threadpool(record, inbox, row, "waiting", reason="approval_required")
    if response.status_code != 200:
        error = response.json()
        if error["stage"] in ("resolve", "validation", "fetch") and error["error_code"]:
            return await run_in_threadpool(record, inbox, row, "failed", reason="resolve_failed",
                retryable=response.status_code in (408, 429, 500, 502, 503, 504))
        raise Unverified
    try:
        result = body(response)
        if (checked_page(url, result) != checked_page(url, original)
                or result["kind"] != original["kind"]):
            raise Unverified
        source = direct(result)
    except (Unverified, KeyError, ValueError, TypeError, AttributeError):
        return await run_in_threadpool(record, inbox, row, "waiting", reason="node_unverified")
    with inbox.store.transaction() as db:
        if active(db, row):
            update(db, row, "succeeded")
            enqueue(db, row, row["attempt"] + 1, json.dumps(source))


async def process(inbox, row):
    from . import operations

    if row["state"] == "publishing":
        return await run_in_threadpool(publish, inbox, row)
    if row["state"] == "dispatching":
        if row["step"] == "refresh":
            return await run_in_threadpool(record, inbox, row, "failed", reason="resolve_interrupted", retryable=True)
        return await run_in_threadpool(record, inbox, row, "waiting", reason="submission_unknown")
    if row["state"] == "pending":
        checked_page(json.loads(row["payload"])["input"]["url"], json.loads(row["resolved"]))
    if row["step"] == "refresh":
        return await refresh(inbox, row)
    with inbox.store.transaction(write=False) as db:
        slot = operations.voice_slot(db, inbox, row)
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        if row["state"] == "pending":
            if row["job_id"]:
                path = "/v1/jobs/" + checked_id(row["job_id"])
                await verify_read(inbox, row, client, slot)
                current = job_view(row, check_read(await client.get(path)))
                if current["status"] != "failed" or not current["retryable"]:
                    return await run_in_threadpool(record, inbox, row, "running")
            await inbox.catalog.verify_voice(client, slot, writing=True)
            if not await run_in_threadpool(dispatch, inbox, row):
                return
            if row["job_id"]:
                response = await client.post(path + "/retry")
            else:
                response = await client.post("/v1/jobs", json={"kind": "transcription",
                                                               "source": json.loads(row["source"])})
            job = job_view(row, response, created=not row["job_id"])
            return await run_in_threadpool(record, inbox, row, "running", job_id=job["id"])
        path = "/v1/jobs/" + checked_id(row["job_id"])
        await verify_read(inbox, row, client, slot)
        job = job_view(row, check_read(await client.get(path)))
        if job["status"] in ("queued", "running"):
            return await run_in_threadpool(record, inbox, row, "running", delay=2)
        if (job["status"] == "failed" and job["retryable"]
                and job.get("error_code") in ("DOWNLOAD_NETWORK_ERROR", "DOWNLOAD_TIMEOUT")):
            return await run_in_threadpool(expired, inbox, row)
        if job["status"] != "succeeded":
            return await run_in_threadpool(record, inbox, row, "failed", reason="transcription_failed",
                                           retryable=job["status"] == "failed" and job["retryable"])
        files = await exports(inbox, row, client, slot, path)
        if files is None:
            return await run_in_threadpool(record, inbox, row, "failed", reason="no_speech")
        await run_in_threadpool(complete, inbox, row, *files)


def due(inbox):
    with inbox.store.transaction(write=False) as db:
        return db.execute(ACTIVE + " AND v.next_check<=? ORDER BY v.next_check LIMIT 16", (time.time(),)).fetchall()


async def advance(inbox, row):
    try:
        await process(inbox, row)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError,
            Unverified, Rejected, OSError, sqlite3.Error) as exc:
        await run_in_threadpool(article.pause, inbox, row, exc, active=active, update=update)


async def serve(inbox):
    while True:
        try:
            rows = await run_in_threadpool(due, inbox)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("托管视频状态读取异常，请核对")
            await asyncio.sleep(5)
            continue
        delay = .05 if rows else .2
        for row in rows:
            try:
                await advance(inbox, row)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("托管视频状态存储异常，请核对")
                delay = 5
        await asyncio.sleep(delay)
