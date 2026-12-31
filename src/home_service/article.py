"""托管图文。仅通过核准的原生 Brew 操作，所有步骤绑定原采集实例。"""

import asyncio
import errno
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.concurrency import run_in_threadpool

from . import links, node_access
from .inbox_files import Rejected
from .registry import Unverified
from .voice_node import TemporaryRead, body, check_read, checked_id


VERSION = 1
PRIMARY = "article.md"
CAPABILITIES = ("link.resolve", "content.collect")
OPTIONAL = ("image.read",)
SITES = {"wechat": "公众号", "x": "X", "xiaohongshu": "小红书"}


def offer(caps):
    platforms = [key for key in SITES if all(key in caps[c].get("platforms", []) for c in CAPABILITIES)]
    if not platforms:
        return
    sites = "、".join(SITES[key] for key in platforms)
    spec = dict(title="保存图文", input={"kind": "link.url", "platforms": platforms}, options=[],
                required_outputs=[PRIMARY], optional_outputs=[],
                data_use=[{"material": "link.url", "destination": f"已批准站点（{sites}）"}])

    if vision := caps.get("image.read"):
        spec["options"].append({"id": "read_images", "type": "boolean", "default": False})
        spec["optional_outputs"].append("ocr.txt")
        spec["data_use"].append({"material": "images", "destination": "OpenCode Go / " + vision["model"]})
    return spec


def disclosures(input, options, offer):
    return offer["data_use"] if options.get("read_images") else offer["data_use"][:1]


def platform(url):
    """与 Brew 取交集。拒绝用户信息、端口、任意子域、分享文案和嵌套链接。"""
    site = links.match(url)
    if (not site or site.route != links.BREW or not url.isprintable() or not url.isascii()
            or re.search(r"[ <>\\]", url) or url.count("://") != 1):
        return
    page = urlsplit(url)
    host = page.netloc.lower()
    if site.key == "wechat" and host == "mp.weixin.qq.com":
        params = parse_qs(page.query)
        if page.path.startswith("/s/") and page.path != "/s/":
            return site.key
        if page.path == "/s" and all(len(params.get(k, [])) == 1 for k in ("__biz", "mid", "idx", "sn")):
            return site.key
    if site.key == "x" and host in ("x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com"):
        return site.key
    if site.key == "xiaohongshu" and host.removeprefix("www.") in site.hosts:
        if links.work_id(site.key, url) or (host.removeprefix("www.") in ("xhslink.com", "xhslink.cn")
                                          and page.path.strip("/")):
            return site.key


def validate(input, options, offer):
    if (platform(input.get("url")) not in offer["input"]["platforms"] or set(input) != {"kind", "url"}
            or input["kind"] != "link.url" or set(options) - {"read_images"}
            or type(options.get("read_images", False)) is not bool or (options and not offer["options"])):
        raise Rejected(400, "INVALID_REQUEST")


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_article_images (
        run_id TEXT, job_id TEXT, file_id TEXT, content BLOB, PRIMARY KEY(run_id,job_id,file_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS home_article_runs (
        run_id TEXT PRIMARY KEY, attempt INTEGER NOT NULL, resolved TEXT, collection TEXT, cancel_requested_at REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS home_article_steps (
        run_id TEXT, attempt INTEGER, request_key TEXT UNIQUE, step TEXT, state TEXT, job_id TEXT,
        reason TEXT, retryable INTEGER DEFAULT 0, next_check REAL DEFAULT 0, failures INTEGER DEFAULT 0,
        saved_collection TEXT, PRIMARY KEY(run_id,attempt))""")


def enqueue(db, run_id, attempt, step, job_id=None):
    db.execute("UPDATE home_article_runs SET attempt=? WHERE run_id=?", (attempt, run_id))
    db.execute("""INSERT INTO home_article_steps(run_id,attempt,request_key,step,state,job_id)
                  VALUES (?,?,?,?,'pending',?)""", (run_id, attempt, uuid.uuid4().hex, step, job_id))


def accept(db, inbox, row):
    db.execute("INSERT INTO home_article_runs(run_id,attempt) VALUES (?,1)", (row["run_id"],))
    enqueue(db, row["run_id"], 1, "resolve")


CURRENT = """SELECT * FROM home_article_steps JOIN home_article_runs USING(run_id,attempt)
             JOIN home_inbox_plans USING(run_id)"""
ACTIVE = CURRENT + " WHERE state IN ('pending','running','dispatching','publishing')"


def progress(db, row):
    step = db.execute(CURRENT + " WHERE run_id=?", (row["run_id"],)).fetchone()
    status = {"pending": "queued", "dispatching": "running", "publishing": "running"}.get(step["state"], step["state"])
    result = dict(status=status, step=step["step"], attempt=step["attempt"], retryable=bool(step["retryable"]))
    if step["cancel_requested_at"] is not None:
        result["cancel_requested_at"] = step["cancel_requested_at"]
    if step["reason"]:
        result["reason"] = step["reason"]
    if status in ("queued", "running"):
        result["poll_after_seconds"] = 3
    return result


def control(db, inbox, row, retry):
    current = db.execute(CURRENT + " WHERE run_id=?", (row["run_id"],)).fetchone()
    if retry is not None:
        if (current["state"] != "failed" or not current["retryable"]
                or current["attempt"] != retry.attempt or current["cancel_requested_at"] is not None):
            raise Rejected(409, "NOT_RETRYABLE")
        if current["reason"] == "collection_expired":
            enqueue(db, row["run_id"], current["attempt"] + 1, "collect")
        else:
            enqueue(db, row["run_id"], current["attempt"] + 1, current["step"], current["job_id"])
            if current["reason"] == "read_interrupted":
                db.execute("UPDATE home_article_steps SET state='running' WHERE run_id=? AND attempt=?",
                           (row["run_id"], current["attempt"] + 1))
        return
    if current["state"] == "succeeded":
        raise Rejected(409, "ALREADY_COMPLETED")
    if current["cancel_requested_at"] is not None or current["state"] == "cancelled":
        return
    db.execute("UPDATE home_article_runs SET cancel_requested_at=? WHERE run_id=?", (time.time(), row["run_id"]))
    if current["state"] == "waiting":
        return
    polling = current["job_id"] and (current["state"] == "running" or current["reason"] == "read_interrupted")
    if current["state"] == "dispatching" or polling:
        update(db, current, "waiting", reason="remote_cancel_unavailable")
    else:
        update(db, current, "cancelled")


def due(inbox):
    with inbox.store.transaction(write=False) as db:
        return db.execute(ACTIVE + " AND next_check<=? ORDER BY next_check LIMIT 16", (time.time(),)).fetchall()


def active(db, row):
    return db.execute(ACTIVE + " AND run_id=? AND attempt=?", (row["run_id"], row["attempt"])).fetchone()


def update(db, row, state, *, reason=None, retryable=False, delay=0, job_id=None, failures=0):
    db.execute("""UPDATE home_article_steps SET state=?, reason=?, retryable=?, next_check=?, failures=?,
                  job_id=coalesce(?,job_id) WHERE run_id=? AND attempt=?""",
               (state, reason, retryable, time.time() + delay, failures, job_id, row["run_id"], row["attempt"]))


def record(inbox, row, state, **kwargs):
    with inbox.store.transaction() as db:
        if active(db, row):
            update(db, row, state, **kwargs)
        elif job_id := kwargs.get("job_id"):
            # 受理响应晚于本地取消，仅留核对证据，不恢复运行。
            db.execute("""UPDATE home_article_steps SET job_id=? WHERE run_id=? AND attempt=? AND job_id IS NULL""",
                       (job_id, row["run_id"], row["attempt"]))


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


def checked_page(url, page):
    """解析和采集共享的作品核验，另保留公众号实际采集依据。"""
    site = platform(url)
    canonical = page["canonical_url"]
    if not site or page["platform"] != site or platform(canonical) != site:
        raise Unverified
    if site == "wechat":
        original, shown = urlsplit(url), urlsplit(canonical)
        if shown.path == "/s":
            if original.path == "/s":
                before, after = parse_qs(original.query), parse_qs(shown.query)
                if any(before[key] != after[key] for key in ("__biz", "mid", "idx")):
                    raise Unverified
        elif shown.path.rstrip("/") != original.path.rstrip("/"):
            raise Unverified
        return None
    if not (identity := links.resolved_work_id(url, page)):
        raise Unverified
    return identity


def collect_url(url, page):
    return url if page["platform"] == "wechat" else page["canonical_url"]


def resolved(inbox, row, result):
    url = json.loads(row["payload"])["input"]["url"]
    checked_page(url, result)
    if row["operation"] == "link.organize" and result["kind"] in ("video", "mixed"):
        from . import mixed

        return mixed.split(inbox, row, result)
    kinds = {"wechat": ("article",), "x": ("post", "article"), "xiaohongshu": ("image",)}
    if result["kind"] not in kinds[result["platform"]]:
        return record(inbox, row, "failed", reason="unsupported_kind")
    with inbox.store.transaction() as db:
        if active(db, row):
            db.execute("UPDATE home_article_runs SET resolved=? WHERE run_id=?", (json.dumps(result), row["run_id"]))
            update(db, row, "succeeded")
            enqueue(db, row["run_id"], row["attempt"] + 1, "collect")


TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def image_list(result, job_id):
    """Brew collect.py 以原文顺序生成 01.jpg 等文件，实况视频不属于原图。"""
    files = result["files"]
    if not isinstance(files, list) or len(files) > 512:
        raise Unverified
    images = []
    seen = set()
    total = 0
    for item in files:
        file_id = checked_id(item["id"])
        path = f"/v1/jobs/{checked_id(job_id)}/files/{file_id}/content"
        if file_id in seen or item["download_url"] != path:
            raise Unverified
        seen.add(file_id)
        mime = item["content_type"]
        if (mime == "video/mp4" and "note_id" in result and images
                and item["filename"] == f"{len(images):02d}-live.mp4"):
            continue
        ext = TYPES[mime]
        n = len(images) + 1
        size = item["size_bytes"]
        if (item["filename"] != f"{n:02d}.{ext}" or type(size) is not int or not 0 < size <= 32 * 1024**2
                or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise Unverified
        total += size
        images.append(dict(id=file_id, media=mime, size=size, sha256=item["sha256"], role=f"image-{n:04d}.{ext}"))
    if len(images) > 256 or total > 128 * 1024**2:
        raise Unverified
    return images


def checked_image(image, data):
    signatures = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",),
                  "image/gif": (b"GIF87a", b"GIF89a"), "image/webp": (b"RIFF",)}
    if (len(data) != image["size"] or hashlib.sha256(data).hexdigest() != image["sha256"]
            or not data.startswith(signatures[image["media"]])
            or (image["media"] == "image/webp" and data[8:12] != b"WEBP")):
        raise Unverified
    return data


def plain(text):
    # 保留正文和小标题。非节点配图的嵌入语法不得变成离线页面的外部资源。
    return text.translate(str.maketrans({"<": "&lt;", ">": "&gt;", "[": "&#91;", "]": "&#93;"}))


def markdown(result, images):
    text = result["desc"] if "note_id" in result else result["text"]
    if not isinstance(text, str) or (not text.strip() and not images):
        raise Unverified
    if result["kind"] != "article":
        if quote := result.get("quote"):
            text += f"\n\n> {quote['author']} (@{quote['username']})\n> {quote['text']}"
        return "\n\n".join([plain(text)] + [f"![]({image['role']})" for image in images])
    parts = []
    for ref, image in zip(result["images"], images):
        before, marker, text = text.partition(f"]({ref})")
        prefix, opening, caption = before.rpartition("![")
        if not marker or not opening:
            raise Unverified
        parts.extend([plain(prefix), plain(caption) + "\n" if caption else "", f"![]({image['role']})"])
    return "".join(parts) + plain(text)


def published(result):
    """页面写的发布时间格式不一，认不出就留空。"""
    value = result.get("published_at")
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return value


def checked_collection(url, original, result, job_id):
    identity = checked_page(url, original)
    site = original["platform"]
    if original["kind"] != result["kind"] or platform(result["canonical_url"]) != site:
        raise Unverified
    images = image_list(result, job_id)
    if site == "xiaohongshu":
        if (not images or result["note_id"] != identity or result.get("platform", site) != site
                or links.work_id(site, result["canonical_url"]) != identity):
            raise Unverified
    elif ("note_id" in result or checked_page(url, result) != identity
          or (site == "wechat" and original["canonical_url"] != result["canonical_url"])
          or not isinstance(result["images"], list) or len(result["images"]) != len(images)
          or result["images"] != original["images"] or result["text"] != original["text"]):
        raise Unverified
    title, author = result["title"] or "", result["author"] or result.get("account") or ""
    if not isinstance(title, str) or not isinstance(author, str):
        raise Unverified
    source = dict(kind="link.url", url=url, platform=site, work_id=identity,
                  canonical_url=original["canonical_url"], title=title, author=author, image_count=len(images),
                  published_at=published(original))
    return dict(source=source, text=markdown(result, images), images=images, job_id=job_id)


def collected(inbox, row, result):
    collection = checked_collection(json.loads(row["payload"])["input"]["url"], json.loads(row["resolved"]),
                                    result, row["job_id"])
    with inbox.store.transaction() as db:
        if active(db, row):
            db.execute("UPDATE home_article_steps SET saved_collection=? WHERE run_id=? AND attempt=?",
                       (json.dumps(collection), row["run_id"], row["attempt"]))
            db.execute("UPDATE home_article_runs SET collection=? WHERE run_id=?",
                       (json.dumps(collection), row["run_id"]))
            update(db, row, "succeeded")
            enqueue(db, row["run_id"], row["attempt"] + 1, "images")


def article_files(db, row, collection):
    files = {PRIMARY: collection["text"].encode()}
    media = {PRIMARY: "text/markdown"}
    saved = dict(db.execute("""SELECT file_id,content FROM home_article_images
                             WHERE run_id=? AND job_id=?""", (row["run_id"], collection["job_id"])))
    for image in collection["images"]:
        files[image["role"]] = checked_image(image, saved[image["id"]])
        media[image["role"]] = image["media"]
    return files, media


def publish(db, inbox, row, collection, *, ocr=None, missing=()):
    if row["operation"] == "link.organize":
        from . import mixed

        update(db, row, "succeeded")
        return mixed.join(db, inbox, row)

    files, media = article_files(db, row, collection)
    if ocr:
        files["ocr.txt"] = ocr.encode()
        media["ocr.txt"] = "text/plain"
    inbox.files.ensure_capacity(db, sum(map(len, files.values())))
    inbox.deliveries.publish(db, row, files, media, collection["source"], list(missing))
    db.execute("DELETE FROM home_article_images WHERE run_id=? AND job_id=?", (row["run_id"], collection["job_id"]))
    update(db, row, "succeeded", reason="images_unread" if missing else None)


def without_vision(inbox, row):
    # 远程已明确拒绝或缺失。先落盘，存储恢复后只从本地副本封存。
    if row["state"] != "publishing":
        return record(inbox, row, "publishing")
    collection = json.loads(row["collection"])
    missing = [f"ocr-{n:04d}.txt" for n in range(1, len(collection["images"]) + 1)]
    with inbox.store.transaction() as db:
        if active(db, row):
            publish(db, inbox, row, collection, missing=[*missing, "ocr.txt"])


def destination_changed(inbox, row):
    from . import operations

    with inbox.store.transaction() as db:
        operations.invalidate_destination(db, inbox, row, "image.read")
        if active(db, row):
            update(db, row, "waiting", reason="approval_required")


def gone(response):
    return (response.status_code == 404
            and response.json()["error_code"] in ("FILE_NOT_FOUND", "JOB_NOT_FOUND"))


def expired(inbox, row):
    if row["step"] == "read_images":
        # 已核验原图仍在 home。可选读图不能改变正文版本。
        return without_vision(inbox, row)
    record(inbox, row, "failed", reason="collection_expired", retryable=True)


def next_image(inbox, row, collection):
    with inbox.store.transaction() as db:
        if not active(db, row):
            return
        saved = {item[0] for item in db.execute("""SELECT file_id FROM home_article_images
            WHERE run_id=? AND job_id=?""", (row["run_id"], collection["job_id"]))}
        for image in collection["images"]:
            if image["id"] not in saved:
                inbox.files.ensure_capacity(db, image["size"])
                return image
        if saved and json.loads(row["payload"])["options"].get("read_images"):
            update(db, row, "succeeded")
            enqueue(db, row["run_id"], row["attempt"] + 1, "read_images")
        else:
            publish(db, inbox, row, collection)


async def copy_image(inbox, row, client, slot):
    collection = json.loads(row["collection"])
    image = await run_in_threadpool(next_image, inbox, row, collection)
    if not image:
        return
    await inbox.catalog.verify_brew(client, slot, writing=False)
    path = f"/v1/jobs/{checked_id(collection['job_id'])}/files/{checked_id(image['id'])}/content"
    async with client.stream("GET", path) as response:
        if response.status_code == 404:
            await response.aread()
            if gone(response):
                return await run_in_threadpool(expired, inbox, row)
        if (check_read(response).status_code != 200 or response.headers.get("content-type") != image["media"]
                or response.headers.get("content-encoding", "identity") != "identity"):
            raise Unverified
        data = bytearray()
        async for block in response.aiter_bytes():
            data.extend(block)
            if len(data) > image["size"]:
                raise Unverified
    verified = checked_image(image, bytes(data))
    with inbox.store.transaction() as db:
        if active(db, row):
            inbox.files.ensure_capacity(db, len(verified))
            db.execute("INSERT INTO home_article_images VALUES (?,?,?,?)",
                       (row["run_id"], collection["job_id"], image["id"], verified))
            update(db, row, "running")


def read_result(inbox, row, result):
    collection = json.loads(row["collection"])
    if (result["source_job_id"] != collection["job_id"] or not isinstance(result["images"], list)
            or len(result["images"]) != len(collection["images"])):
        raise Unverified
    missing, blocks = [], []
    for n, (image, item) in enumerate(zip(collection["images"], result["images"]), 1):
        if item["file_id"] != image["id"] or item["filename"] != f"{n:02d}.{TYPES[image['media']]}":
            raise Unverified
        if item["error_code"]:
            missing.append(f"ocr-{n:04d}.txt")
        else:
            if not isinstance(item["text"], str) or not isinstance(item["description"], str):
                raise Unverified
            # 上游 material 会把成功项重新编号。保留源图序号，避免部分失败后错配。
            blocks.append(f"## 图 {n}\n文字：{item['text']}\n内容：{item['description']}")
    if not blocks:
        missing.append("ocr.txt")
    with inbox.store.transaction() as db:
        if active(db, row):
            publish(db, inbox, row, collection, ocr="\n\n".join(blocks), missing=missing)


def job_view(response, row, created=False):
    job = body(response, 201 if created else 200)
    if (job["kind"] != row["step"] or (row["job_id"] and job["id"] != row["job_id"])
            or job["status"] not in ("queued", "running", "succeeded", "cancelled", "failed")
            or type(job["retryable"]) is not bool):
        raise Unverified
    checked_id(job["id"])
    return job


async def process(inbox, row):
    from . import operations

    if row["state"] == "publishing":
        return await run_in_threadpool(without_vision, inbox, row)
    if row["state"] == "dispatching":
        if row["step"] == "resolve":
            return await run_in_threadpool(record, inbox, row, "failed", reason="resolve_interrupted", retryable=True)
        return await run_in_threadpool(record, inbox, row, "waiting", reason="submission_unknown")
    with inbox.store.transaction(write=False) as db:
        slot = operations.brew_slot(db, inbox, row)
    async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
        if row["step"] == "images":
            return await copy_image(inbox, row, client, slot)
        if row["state"] == "pending":
            if row["job_id"]:
                path = "/v1/jobs/" + checked_id(row["job_id"])
                await inbox.catalog.verify_brew(client, slot, writing=False)
                response = check_read(await client.get(path))
                if gone(response):
                    return await run_in_threadpool(expired, inbox, row)
                current = job_view(response, row)
                if current.get("error_code") == "DESTINATION_MISMATCH" and row["step"] == "read_images":
                    return await run_in_threadpool(destination_changed, inbox, row)
                if current["status"] != "failed" or not current["retryable"]:
                    return await run_in_threadpool(record, inbox, row, "running")
            url = json.loads(row["payload"])["input"]["url"]
            if row["step"] == "collect":
                page = json.loads(row["resolved"])
                # 旧库可能已拆分分支。新派、重试和原图过期后的重采都按原操作复核作品。
                operations.BUILTINS[row["operation"]].checked_page(url, page)
                url = collect_url(url, page)
            headers = {}
            if row["step"] == "read_images":
                collection = json.loads(row["collection"])
                payload = {"kind": "read_images", "source_job_id": checked_id(collection["job_id"]),
                           "file_ids": [checked_id(image["id"]) for image in collection["images"]]}
                with inbox.store.transaction(write=False) as db:
                    headers = operations.model_headers(db, row, "image.read")
            else:
                payload = {"kind": "collect", "url": url}
            await inbox.catalog.verify_brew(client, slot, writing=True)
            if not await run_in_threadpool(dispatch, inbox, row):
                return
            if row["step"] == "resolve":
                response = await client.post("/v1/resolve", json={"url": url})
                # 同步解析不创建任务。只有明确的应用级失败可由原设备重新请求。
                if node_access.site_restricted(response):
                    return await run_in_threadpool(record, inbox, row, "failed", reason="site_restricted")
                if response.status_code not in (200, 401, 403):
                    error = response.json()
                    if error["stage"] in ("resolve", "validation", "fetch") and error["error_code"]:
                        return await run_in_threadpool(record, inbox, row, "failed", reason="resolve_failed",
                            retryable=response.status_code in (408, 429, 500, 502, 503, 504))
                if response.status_code == 200:
                    try:
                        return await run_in_threadpool(resolved, inbox, row, body(response))
                    except (KeyError, TypeError, ValueError, Unverified):
                        return await run_in_threadpool(record, inbox, row, "waiting", reason="node_unverified")
                return await run_in_threadpool(record, inbox, row, "waiting", reason="approval_required")
            if row["job_id"]:
                response = await client.post(path + "/retry", headers=headers)
            else:
                response = await client.post("/v1/jobs", json=payload, headers=headers)
            if row["step"] == "read_images":
                if response.status_code == 412:
                    return await run_in_threadpool(destination_changed, inbox, row)
                if gone(response):
                    return await run_in_threadpool(without_vision, inbox, row)
                if not row["job_id"] and response.status_code == 422:
                    error = body(response, 422)
                    if error.get("stage") == "validation" and error.get("error_code") == "INVALID_REQUEST":
                        # 已明确未建单。持久化为无任务号的只读复核，重启后不再提交模型。
                        return await run_in_threadpool(record, inbox, row, "running", reason="checking_source")
            job = job_view(response, row, created=not row["job_id"])
            if row["step"] == "collect" and not row["job_id"]:
                # 过期后只能用新的采集编号。禁止旧版已复制的文件混入新版本。
                with inbox.store.transaction(write=False) as db:
                    if db.execute("""SELECT 1 FROM home_article_steps WHERE run_id=? AND job_id=?""",
                                  (row["run_id"], job["id"])).fetchone():
                        raise Unverified
            return await run_in_threadpool(record, inbox, row, "running", job_id=job["id"])
        if row["step"] == "read_images" and not row["job_id"]:
            source = checked_id(json.loads(row["collection"])["job_id"])
            await inbox.catalog.verify_brew(client, slot, writing=False)
            response = check_read(await client.get(f"/v1/jobs/{source}/files"))
            if not gone(response):
                listing = body(response)
                if type(listing["total"]) is not int or listing["total"] != 0 or listing["items"] != []:
                    raise Unverified
            return await run_in_threadpool(without_vision, inbox, row)
        path = "/v1/jobs/" + checked_id(row["job_id"])
        await inbox.catalog.verify_brew(client, slot, writing=False)
        response = check_read(await client.get(path))
        if gone(response):
            return await run_in_threadpool(expired, inbox, row)
        job = job_view(response, row)
        if job["status"] in ("queued", "running"):
            return await run_in_threadpool(record, inbox, row, "running", delay=2)
        if job["status"] == "failed" and row["step"] == "read_images":
            if job.get("error_code") == "DESTINATION_MISMATCH":
                return await run_in_threadpool(destination_changed, inbox, row)
            if not job["retryable"]:
                return await run_in_threadpool(without_vision, inbox, row)
        if job["status"] != "succeeded":
            return await run_in_threadpool(record, inbox, row, job["status"], reason=row["step"] + "_failed",
                                           retryable=job["status"] == "failed" and job["retryable"])
        await inbox.catalog.verify_brew(client, slot, writing=False)
        response = check_read(await client.get(path + "/result"))
        if gone(response):
            return await run_in_threadpool(expired, inbox, row)
        envelope = body(response)
        if (envelope["job_id"] != job["id"] or envelope["kind"] != row["step"]
                or envelope["status"] != "succeeded"):
            raise Unverified
        complete = collected if row["step"] == "collect" else read_result
        await run_in_threadpool(complete, inbox, row, envelope["result"])


def pause(inbox, row, exc, *, active=active, update=update):
    with inbox.store.transaction() as db:
        if current := active(db, row):
            if current["state"] == "dispatching":
                if "step" in current.keys() and current["step"] in ("resolve", "refresh"):
                    # 解析是同步读取，节点不建任务。回执丢失时重新解析不会产生重复任务。
                    return update(db, current, "failed", reason="resolve_interrupted", retryable=True)
                return update(db, current, "waiting", reason="submission_unknown")
            storage = current["reason"] in ("insufficient_storage", "storage_unavailable")
            full = (isinstance(exc, Rejected) and exc.status == 507
                    or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
                    or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT))
            if full or isinstance(exc, (sqlite3.Error, OSError)):
                failures = current["failures"] if storage else 0
                reason = "insufficient_storage" if full else "storage_unavailable"
                update(db, current, current["state"], reason=reason,
                       delay=min(300, 5 * 2 ** min(6, failures)), failures=failures + 1)
                return
            if isinstance(exc, (httpx.TransportError, TemporaryRead)):
                failures = 0 if storage else current["failures"]
                if failures < 4:
                    update(db, current, current["state"], delay=2 ** failures, failures=failures + 1)
                    return
                reason = "read_interrupted" if current["state"] == "running" else "probe_interrupted"
                update(db, current, "failed", reason=reason, retryable=True)
                return
            update(db, current, "waiting", reason="node_unverified")


async def advance(inbox, row):
    try:
        await process(inbox, row)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError,
            Unverified, Rejected, OSError, sqlite3.Error) as exc:
        await run_in_threadpool(pause, inbox, row, exc)


async def serve(inbox):
    while True:
        try:
            rows = await run_in_threadpool(due, inbox)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("托管图文状态读取异常，请核对")
            await asyncio.sleep(5)
            continue
        delay = .05 if rows else .2
        for row in rows:
            try:
                await advance(inbox, row)
            except sqlite3.Error:
                # 连退避时间都无法落盘时仍处理同批其余运行，再放慢整轮读取。
                logging.getLogger(__name__).warning("托管图文状态存储异常，请核对")
                delay = 5
        await asyncio.sleep(delay)
