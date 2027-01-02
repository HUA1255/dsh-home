"""研究短文。在托管入口按设备授权提交。"""

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time

import httpx
from fastapi.concurrency import run_in_threadpool
from pydantic import AnyHttpUrl, BaseModel

from . import article, node_access, node_progress, registry
from .inbox_files import Rejected

VERSION = 1
PRIMARY = "essay.md"
MAX_REFERENCE_BYTES = 256 * 1024
CAPABILITIES = ("research.essay",)
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024


PROMPT_MAX = 200          # Brew EssayJobRequest.prompt 的 maxLength
AVOID_TITLES_MAX = 100    # Brew EssayJobRequest.avoid_titles 的 maxItems


class InvalidEssayRequest(ValueError):
    pass


def parse_request(payload: dict) -> tuple[str, list[str]]:
    """校验研究短文的输入和选项，返回 (prompt, avoid_titles)。限制和 Brew 一致，在 home 先拦下。"""
    if not isinstance(payload, dict):
        raise InvalidEssayRequest("请求体要是 JSON 对象")
    prompt = payload.get("prompt")
    if prompt is None:
        prompt = ""
    if not isinstance(prompt, str):
        raise InvalidEssayRequest("prompt 要是字符串")
    prompt = prompt.strip()
    if len(prompt) > PROMPT_MAX:
        raise InvalidEssayRequest(f"prompt 最多 {PROMPT_MAX} 个字")
    titles = payload.get("avoid_titles")
    if titles is None:
        titles = []
    if not isinstance(titles, list) or not all(isinstance(t, str) for t in titles):
        raise InvalidEssayRequest("avoid_titles 要是字符串数组")
    titles = [t.strip() for t in titles if t.strip()]
    if len(titles) > AVOID_TITLES_MAX:
        raise InvalidEssayRequest(f"avoid_titles 最多 {AVOID_TITLES_MAX} 条")
    return prompt, titles


def offer(caps):
    return dict(title="研究短文", input={"kind": "essay.prompt", "max_chars": PROMPT_MAX},
                options=[{"id": "avoid_titles", "type": "string_list", "max_items": AVOID_TITLES_MAX}],
                required_outputs=[PRIMARY, "references.json"], optional_outputs=[],
                data_use=[
                    {"material": "写作方向、避重标题和检索网页内容",
                     "destination": "OpenCode Go / " + caps["research.essay"]["model"]},
                    {"material": "模型生成的检索词", "destination": "Tavily"},
                    {"material": "搜索结果网址", "destination": "搜索结果对应的公开网站"}])


def validate(input, options, offer):
    titles = options.get("avoid_titles", [])
    if (set(input) != {"prompt"} or not isinstance(input["prompt"], str)
            or len(input["prompt"]) > PROMPT_MAX or options.keys() - {"avoid_titles"}
            or not isinstance(titles, list) or len(titles) > AVOID_TITLES_MAX):
        raise Rejected(400, "INVALID_REQUEST")
    try:
        parse_request(input | options)
    except InvalidEssayRequest:
        raise Rejected(400, "INVALID_REQUEST") from None


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_essay_attempts (
        run_id TEXT, attempt INTEGER, state TEXT NOT NULL, job_id TEXT,
        reason TEXT, retryable INTEGER DEFAULT 0, next_check REAL DEFAULT 0, failures INTEGER DEFAULT 0,
        PRIMARY KEY(run_id,attempt))""")
    db.execute("""CREATE TABLE IF NOT EXISTS home_essay_cancellations (
        run_id TEXT PRIMARY KEY, cancel_requested_at REAL NOT NULL, previous_reason TEXT)""")
    db.execute("""CREATE INDEX IF NOT EXISTS home_essay_due ON home_essay_attempts(next_check)
        WHERE state IN ('queued','dispatching','running')""")


def accept(db, inbox, row):
    db.execute("INSERT INTO home_essay_attempts(run_id,attempt,state) VALUES (?,1,'queued')", (row["run_id"],))


def current(db, row):
    return db.execute("SELECT * FROM home_essay_attempts "
                      "LEFT JOIN home_essay_cancellations USING(run_id) WHERE run_id=? ORDER BY attempt DESC LIMIT 1",
                      (row["run_id"],)).fetchone()


def active(db, row):
    task = current(db, row)
    if task["attempt"] == row["attempt"] and task["state"] in ("queued", "dispatching", "running"):
        return task


def progress(db, row):
    task = current(db, row)
    state = task["state"]
    result = dict(step="essay", attempt=task["attempt"], status="running" if state == "dispatching" else state,
                  retryable=bool(task["retryable"]))
    if task["reason"]:
        result["reason"] = task["reason"]
    if task["cancel_requested_at"] is not None:
        result["cancel_requested_at"] = task["cancel_requested_at"]
        if task["previous_reason"]:
            result["previous_reason"] = task["previous_reason"]
    if result["status"] in ("queued", "running"):
        result["poll_after_seconds"] = 3
    return result | node_progress.view(db, row["run_id"], task["attempt"], result["status"])


def due(inbox):
    with inbox.store.transaction(write=False) as db:
        return db.execute("""SELECT * FROM home_essay_attempts JOIN home_inbox_plans USING(run_id)
            WHERE state IN ('queued','dispatching','running') AND next_check<=?
            ORDER BY next_check LIMIT 32""", (time.time(),)).fetchall()


def update(db, row, state, *, reason=None, job_id=None, retryable=False, delay=0, failures=0):
    db.execute("""UPDATE home_essay_attempts SET state=?, reason=?, job_id=coalesce(?,job_id),
        retryable=?, next_check=?, failures=? WHERE run_id=? AND attempt=?""",
        (state, reason, job_id, retryable, time.time() + delay, failures, row["run_id"], row["attempt"]))


def dispatch(inbox, row):
    from . import operations

    with inbox.store.transaction() as db:
        task = active(db, row)
        if not task or task["state"] != "queued":
            return
        if not operations.authorized(db, inbox, row):
            update(db, row, "waiting", reason="node_unverified")
            return
        operations.adopt(db, inbox, row)
        headers = operations.model_headers(db, row, "research.essay")
        update(db, row, "dispatching")
        return headers


def record(inbox, row, state, *, files=None, media=None, **fields):
    with inbox.store.transaction() as db:
        task = current(db, row)
        if task["reason"] == "remote_cancel_unavailable" and fields.get("job_id"):
            db.execute("UPDATE home_essay_attempts SET job_id=? WHERE run_id=? AND attempt=?",
                       (fields["job_id"], row["run_id"], row["attempt"]))
        if task["attempt"] != row["attempt"] or task["state"] not in ("queued", "dispatching", "running"):
            return
        if files:
            inbox.files.ensure_capacity(db, sum(map(len, files.values())))
            inbox.deliveries.publish(db, row, files,
                                     {PRIMARY: "text/markdown", "references.json": "application/json", **(media or {})},
                                     {"kind": "essay.prompt"}, [])
        update(db, row, state, **fields)


def job_from(response, expected, created=False):
    if response.status_code != (201 if created else 200):
        raise registry.Unverified
    job = response.json()
    if (job["kind"] != "essay" or not isinstance(job["id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job["id"])
            or (expected and job["id"] != expected) or type(job["retryable"]) is not bool
            or job["status"] not in ("queued", "running", "failed", "cancelled", "succeeded")):
        raise registry.Unverified
    return job


def mismatch(job):
    return job["status"] == "failed" and job.get("error_code") == "DESTINATION_MISMATCH"


class Reference(BaseModel, extra="forbid", strict=True):
    n: int
    title: str
    url: AnyHttpUrl
    site: str
    author: str | None = None
    published_at: str | None = None
    accessed_at: str


def outputs(response, job_id, excluded):
    if response.status_code != 200:
        raise registry.Unverified
    body = response.json()
    result = body["result"]
    title, text, refs = result["title"], result["markdown"], result["references"]
    if (body["job_id"] != job_id or body["status"] != "succeeded" or body["kind"] != "essay"
            or result["kind"] != "essay" or not isinstance(title, str) or not title.replace("\ufeff", "").strip()
            or title.strip().casefold() in {t.casefold() for t in excluded}
            or not isinstance(text, str) or not isinstance(refs, list) or not refs):
        raise registry.Unverified
    citations = list(dict.fromkeys(re.findall(r"\[([0-9]+)\]", text)))
    if citations != [str(i) for i in range(1, len(refs) + 1)]:
        raise registry.Unverified
    for i, item in enumerate(refs, 1):
        ref = Reference.model_validate(item)
        # AnyHttpUrl 核对主机和端口。另按 Beer 的限制检查原文，保留引用原网址。
        url = item["url"]
        if (ref.n != i or not re.match(r"^https?://[^/?#]+", url, re.I)
                or "@" in url.split("/", 3)[2] or re.search(r"[\s<>\\\x00-\x1f\x7f\ufeff]", url)):
            raise registry.Unverified
    metadata = json.dumps({"title": title, "references": refs}, ensure_ascii=False).encode()
    if len(metadata) > MAX_REFERENCE_BYTES:
        raise registry.Unverified
    return {PRIMARY: text.encode(), "references.json": metadata}


def image_list(result):
    """正文里的配图，键为标记编号。图片是附加内容，信息不对的只去掉这一张。"""
    items, files = result.get("images"), result.get("files")
    if not isinstance(items, list) or not isinstance(files, list):
        return {}
    known = {f["id"]: f for f in files if isinstance(f, dict) and isinstance(f.get("id"), str)}
    sites = {ref["n"]: ref["site"] for ref in result["references"]}
    images = {}
    for n, item in enumerate(items[:MAX_IMAGES], 1):
        try:
            file, number = known[item["file_id"]], item["reference"]
            file_id, media, size = article.checked_id(file["id"]), file["content_type"], file["size_bytes"]
            origin = "来源：" + caption(sites[number])
            if media in article.TYPES and type(size) is int and 0 < size <= MAX_IMAGE_BYTES:
                images[n] = dict(id=file_id, media=media, size=size, sha256=file["sha256"],
                                 caption=" · ".join(filter(None, [caption(item["caption"]), origin])))
        except (KeyError, TypeError, ValueError, registry.Unverified):
            continue
    return images


def caption(text):
    """图注来自模型和网页，不能带出引用编号、链接、HTML 或强调标记。"""
    return " ".join(re.sub(r"[\[\]<>*`\\\x00-\x1f\x7f]", " ", text).split())


async def download(client, job_id, image, failures):
    """取回一张图。临时故障或传坏时整体重试一次，仍不行就放弃这一张。"""
    try:
        async with client.stream("GET", f"/v1/jobs/{job_id}/files/{image['id']}/content") as response:
            if response.status_code == 404:
                return b""
            registry.check_read(response)
            data = bytearray()
            if response.status_code == 200:
                async for block in response.aiter_bytes():
                    data.extend(block)
                    if len(data) > image["size"]:
                        break
        if hashlib.sha256(data).hexdigest() != image["sha256"]:
            raise registry.TemporaryRead
    except (httpx.TransportError, registry.TemporaryRead):
        if failures < 1:
            raise
        return b""
    return await run_in_threadpool(article.portable, image, bytes(data))


def illustrated(text, images):
    """把标记换成交付文件名，图注写在图下。没取到、重复和来路不明的标记去掉。"""
    files, media = {}, {}

    def place(match):
        image = images.pop(int(match[1]), None) if match[1] else None
        if not image:
            return ""
        role = f"image-{len(files) + 1:04d}.{article.TYPES[image['media']]}"
        files[role], media[role] = image["content"], image["media"]
        return f"\n\n![]({role})\n\n*{image['caption']}*\n\n"

    text = re.sub(r"!\[[^\]\n]*\]\((?:image:([0-9]{1,2})|[^)\n]*)\)", place, text)
    return re.sub(r"\n{3,}", "\n\n", text).strip(), files, media


async def read_job(inbox, row, client, slot, path):
    await inbox.catalog.verify_brew(client, slot, writing=False)
    with inbox.store.transaction(write=False) as db:
        if not active(db, row):
            raise registry.Unverified
    return registry.check_read(await client.get(path))


async def process(inbox, row):
    from . import operations

    if row["state"] == "dispatching":
        raise registry.Unverified  # 上次进程在提交途中中断，由 pause 续接。
    with inbox.store.transaction(write=False) as db:
        slot = operations.brew_slot(db, inbox, row)
    payload = json.loads(row["payload"])
    prompt, titles = parse_request(payload["input"] | payload["options"])
    job_id = row["job_id"]
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        if job_id:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
                raise registry.Unverified
            job = job_from(await read_job(inbox, row, client, slot, f"/v1/jobs/{job_id}"), job_id)
            if mismatch(job):
                raise registry.DestinationChanged
        elif row["state"] != "queued":
            raise registry.Unverified
        if row["state"] == "queued" and (not job_id or (job["status"] == "failed" and job["retryable"])):
            await inbox.catalog.verify_brew(client, slot, writing=True)
            headers = await run_in_threadpool(dispatch, inbox, row)
            if not headers:
                return
            if job_id:
                response = await client.post(f"/v1/jobs/{job_id}/retry", headers=headers)
            else:
                response = await client.post("/v1/jobs", headers=headers,
                                             json=dict(kind="essay", prompt=prompt, avoid_titles=titles))
            if response.status_code == 412:
                raise registry.DestinationChanged
            job = job_from(response, job_id, created=not job_id)
            if mismatch(job):
                raise registry.DestinationChanged
            await run_in_threadpool(record, inbox, row, "running", job_id=job["id"])
            return
        if job["status"] == "failed":
            await run_in_threadpool(record, inbox, row, "failed", reason="essay_failed", retryable=job["retryable"])
        elif job["status"] == "cancelled":
            await run_in_threadpool(record, inbox, row, "cancelled")
        elif job["status"] == "succeeded":
            result = await read_job(inbox, row, client, slot, f"/v1/jobs/{job_id}/result")
            files = outputs(result, job_id, titles)
            images = image_list(result.json()["result"])
            for n in list(images):
                images[n]["content"] = await download(client, job_id, images[n], row["failures"])
                if not images[n]["content"]:
                    del images[n]
            text, pictures, media = illustrated(files[PRIMARY].decode(), images)
            files = {**files, PRIMARY: text.encode(), **pictures}
            await run_in_threadpool(record, inbox, row, "succeeded", files=files, media=media)
        else:
            await run_in_threadpool(node_progress.note, inbox, row, job)
            await run_in_threadpool(record, inbox, row, "running", delay=3)


def insert(db, run_id, attempt, job_id=None, delay=0):
    db.execute("INSERT INTO home_essay_attempts(run_id,attempt,state,job_id,next_check) VALUES (?,?,'queued',?,?)",
               (run_id, attempt, job_id, time.time() + delay))


def again(db, row):
    insert(db, row["run_id"], row["attempt"] + 1, delay=article.RESEND_DELAY)


async def advance(inbox, row):
    try:
        await process(inbox, row)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError,
            registry.Unverified, Rejected, OSError, RecursionError, sqlite3.Error) as exc:
        await run_in_threadpool(article.pause, inbox, row, exc, table="home_essay_attempts",
                                active=active, update=update, again=again)


async def serve(inbox):
    while True:
        try:
            rows = await run_in_threadpool(due, inbox)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("托管短文状态读取异常，请核对")
            await asyncio.sleep(5)
            continue
        delay = .25
        for row in rows:
            try:
                await advance(inbox, row)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("托管短文状态存储异常，请核对")
                delay = 5
        await asyncio.sleep(delay)


def control(db, inbox, row, retry):
    task = current(db, row)
    if retry is None:
        if task["state"] == "succeeded":
            raise Rejected(409, "ALREADY_COMPLETED")
        if task["cancel_requested_at"] is not None:
            return
        db.execute("INSERT INTO home_essay_cancellations VALUES (?,?,?)", (row["run_id"], time.time(), task["reason"]))
        remote = task["state"] in ("running", "dispatching") or (task["job_id"] and task["state"] == "waiting")
        update(db, task, "cancelled", reason="remote_cancel_unavailable" if remote else None)
        return
    if retry.attempt != task["attempt"] or task["state"] != "failed" or not task["retryable"]:
        raise Rejected(409, "NOT_RETRYABLE")
    insert(db, row["run_id"], task["attempt"] + 1, None if task["reason"] in article.FRESH else task["job_id"])
