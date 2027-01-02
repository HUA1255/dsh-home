"""托管图文。仅通过核准的原生 Brew 操作，所有步骤绑定原采集实例。"""

import asyncio
import errno
import hashlib
import io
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
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

from . import links, node_access, node_progress
from .inbox_files import Rejected
from .registry import DestinationChanged, NodeUnready, TemporaryRead, Unverified, check_read
from .voice_node import body, checked_id


register_heif_opener()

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


# 上游偶尔在标题、作者或正文里带出临时媒体地址，去掉再入库或返回。
MEDIA_URL = re.compile(rb"""https?://(?:video[.]twimg[.]com|[a-z0-9._-]+[.]xhscdn[.]com)/[^\s"'<>()\[\]\\]*""", re.I)


def shown_title(row):
    """采集到的标题优先，还没采集时用解析结果。"""
    for saved, pick in ((row["collection"], lambda c: c["source"]["title"]), (row["resolved"], lambda r: r.get("title"))):
        if saved and isinstance(title := pick(json.loads(saved)), str):
            if text := node_progress.line(MEDIA_URL.sub(b"", title.encode()).decode()):
                return text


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
    if title := shown_title(step):
        result["title"] = title
    return result | node_progress.view(db, row["run_id"], step["attempt"], status, "article")


def control(db, inbox, row, retry):
    current = db.execute(CURRENT + " WHERE run_id=?", (row["run_id"],)).fetchone()
    if retry is not None:
        if (current["state"] != "failed" or not current["retryable"]
                or current["attempt"] != retry.attempt or current["cancel_requested_at"] is not None):
            raise Rejected(409, "NOT_RETRYABLE")
        if current["reason"] == "collection_expired":
            enqueue(db, row["run_id"], current["attempt"] + 1, "collect")
        else:
            # 结果不能用时重做这一步，其余失败先沿用原任务号。
            fresh = current["reason"] in FRESH
            step = "collect" if fresh and current["step"] == "images" else current["step"]
            enqueue(db, row["run_id"], current["attempt"] + 1, step, None if fresh else current["job_id"])
        return
    if current["state"] == "succeeded":
        raise Rejected(409, "ALREADY_COMPLETED")
    if current["cancel_requested_at"] is not None or current["state"] == "cancelled":
        return
    db.execute("UPDATE home_article_runs SET cancel_requested_at=? WHERE run_id=?", (time.time(), row["run_id"]))
    remote = current["state"] == "dispatching" or (current["job_id"] and current["state"] in ("running", "waiting"))
    update(db, current, "cancelled", reason="remote_cancel_unavailable" if remote else None)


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
            update(db, row, "waiting", reason="node_unverified")
            return False
        operations.adopt(db, inbox, row)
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
MAX_IMAGE = 32 * 1024**2
# 这些失败要重新提交，沿用原任务号只会得到同样的结果。
FRESH = ("result_invalid", "destination_changed", "submission_unknown")
RESENDS = 2
RESEND_DELAY = 5
LOST = "（这张图没能保存，可打开原文查看）"


def image_list(result, job_id):
    """节点按原文顺序编号，如 01.jpg。实况视频和过大的图不取，正文里注明。"""
    images, total = [], 0
    for n, item in enumerate((f for f in result["files"] if not f["content_type"].startswith("video/")), 1):
        file_id, media, size = checked_id(item["id"]), item["content_type"], item["size_bytes"]
        number = re.match(r"[0-9]+", item["filename"])
        kept = 0 < size <= MAX_IMAGE and total + size <= 4 * MAX_IMAGE and len(images) < 256
        total += size if kept else 0
        # Obsidian 不能显示 HEIC 等格式，保存时转成 JPG。
        images.append(dict(id=file_id, media=media if media in TYPES else "image/jpeg", size=size, kept=kept,
                           sha256=item["sha256"], role=f"image-{n:04d}.{TYPES.get(media, 'jpg')}",
                           position=int(number[0]) if number else n))
    return images


def portable(image, data):
    """返回可直接显示的图片。认不出或转不了时返回空，由正文注明。"""
    signatures = {"image/jpeg": (b"\xff\xd8\xff",), "image/png": (b"\x89PNG\r\n\x1a\n",),
                  "image/gif": (b"GIF87a", b"GIF89a"), "image/webp": (b"RIFF",)}
    if data.startswith(signatures[image["media"]]) and (image["media"] != "image/webp" or data[8:12] == b"WEBP"):
        return data
    try:
        with Image.open(io.BytesIO(data)) as picture:
            output = io.BytesIO()
            ImageOps.exif_transpose(picture).convert("RGB").save(
                output, image["media"].removeprefix("image/").upper(), quality=92)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return b""
    return output.getvalue() if output.tell() <= MAX_IMAGE else b""


def plain(text):
    # 保留正文和小标题。非节点配图的嵌入语法不得变成离线页面的外部资源。
    return text.translate(str.maketrans({"<": "&lt;", ">": "&gt;", "[": "&#91;", "]": "&#93;"}))


def markdown(result, images):
    text = (result["desc"] if "note_id" in result else result["text"]) or ""
    if result["kind"] != "article":
        if quote := result.get("quote"):
            text += f"\n\n> {quote['author']} (@{quote['username']})\n> {quote['text']}"
        return "\n\n".join([plain(text)] + [f"![]({image['role']})" for image in images])
    parts, rest = [], []
    # 没有采到的配图不留原站地址。
    absent = [ref for n, ref in enumerate(result["images"], 1) if n not in {image["position"] for image in images}]
    for ref in absent:
        text = re.sub(r"!\[[^\]\n]*\]\(" + re.escape(ref) + r"\)", LOST, text, count=1)
    refs = result["images"]
    for image in images:
        ref = refs[image["position"] - 1] if 0 < image["position"] <= len(refs) else None
        before, marker, after = text.partition(f"]({ref})")
        prefix, opening, caption = before.rpartition("![")
        if not marker or not opening:
            # 正文里找不到位置的图放在文末。
            rest.append(f"\n\n![]({image['role']})")
            continue
        parts.extend([plain(prefix), plain(caption) + "\n" if caption else "", f"![]({image['role']})"])
        text = after
    return "".join(parts) + plain(text) + "".join(rest)


def published(result):
    """页面写的发布时间格式不一，认不出就留空。"""
    value = result.get("published_at")
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return value


def checked_collection(url, original, result, job_id):
    """只核对采到的确实是这篇作品。正文和图片以采集结果为准。"""
    site = original["platform"]
    identity = checked_page(url, original)
    if platform(result["canonical_url"]) != site:
        raise Unverified
    if site != "wechat" and (links.work_id(site, result["canonical_url"]) != identity
                             or result.get("note_id", identity) != identity):
        raise Unverified
    images = image_list(result, job_id)
    text = markdown(result, images)
    if not images and not text.strip():
        raise Unverified
    title, author = result["title"] or "", result["author"] or result.get("account") or ""
    source = dict(kind="link.url", url=url, platform=site, work_id=identity,
                  canonical_url=original["canonical_url"], title=str(title), author=str(author),
                  image_count=len(images), published_at=published(original))
    return dict(source=source, text=text, images=images, job_id=job_id)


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
    """没能保存的图不进成果，正文原位注明。其余图片重新连续编号。"""
    text, media, files = collection["text"], {PRIMARY: "text/markdown"}, {}
    saved = dict(db.execute("""SELECT file_id,content FROM home_article_images
                             WHERE run_id=? AND job_id=?""", (row["run_id"], collection["job_id"])))
    for image in collection["images"]:
        role = f"image-{len(files) + 1:04d}.{TYPES[image['media']]}"
        kept = saved[image["id"]]
        text = text.replace(f"![]({image['role']})", f"![]({role})" if kept else LOST, 1)
        if kept:
            files[role], media[role] = kept, image["media"]
    source = {**collection["source"], "image_count": len(files)}
    return {PRIMARY: text.encode(), **files}, media, source


def publish(db, inbox, row, collection, *, ocr=None, missing=()):
    if row["operation"] == "link.organize":
        from . import mixed

        update(db, row, "succeeded")
        return mixed.join(db, inbox, row)

    files, media, source = article_files(db, row, collection)
    if ocr:
        files["ocr.txt"] = ocr.encode()
        media["ocr.txt"] = "text/plain"
    inbox.files.ensure_capacity(db, sum(map(len, files.values())))
    inbox.deliveries.publish(db, row, files, media, source, list(missing))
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
                if not image.get("kept", True):
                    keep(db, row, collection, image, b"")
                    continue
                inbox.files.ensure_capacity(db, image["size"])
                return image
        if saved and json.loads(row["payload"])["options"].get("read_images"):
            update(db, row, "succeeded")
            enqueue(db, row["run_id"], row["attempt"] + 1, "read_images")
        else:
            publish(db, inbox, row, collection)


def keep(db, row, collection, image, content):
    db.execute("INSERT OR IGNORE INTO home_article_images VALUES (?,?,?,?)",
               (row["run_id"], collection["job_id"], image["id"], content))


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
        check_read(response)
        data = bytearray()
        if response.status_code == 200:
            async for block in response.aiter_bytes():
                data.extend(block)
                if len(data) > image["size"]:
                    break
    if hashlib.sha256(data).hexdigest() != image["sha256"]:
        # 传坏了重取，仍不对就放弃这一张。
        if row["failures"] < 1:
            raise TemporaryRead
        data = b""
    verified = await run_in_threadpool(portable, image, bytes(data))
    with inbox.store.transaction() as db:
        if active(db, row):
            inbox.files.ensure_capacity(db, len(verified))
            keep(db, row, collection, image, verified)
            update(db, row, "running")


def read_result(inbox, row, result):
    collection = json.loads(row["collection"])
    if (result["source_job_id"] != collection["job_id"] or not isinstance(result["images"], list)
            or len(result["images"]) != len(collection["images"])):
        raise Unverified
    missing, blocks = [], []
    for n, (image, item) in enumerate(zip(collection["images"], result["images"]), 1):
        if item["file_id"] != image["id"]:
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
        raise Unverified  # 上次进程在提交途中中断，由 pause 续接。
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
                if current.get("error_code") == "DESTINATION_MISMATCH":
                    raise DestinationChanged
                if current["status"] != "failed" or not current["retryable"]:
                    return await run_in_threadpool(record, inbox, row, "running")
            url = json.loads(row["payload"])["input"]["url"]
            if row["step"] == "collect":
                page = json.loads(row["resolved"])
                # 旧库可能已拆分分支。新派、重试和原图过期后的重采都按原操作复核作品。
                operations.BUILTINS[row["operation"]].checked_page(url, page)
                url = collect_url(url, page)
            if row["step"] == "read_images":
                with inbox.store.transaction(write=False) as db:
                    spec = operations.current(db, inbox, row)
                if spec and "image.read" not in spec["models"]:
                    return await run_in_threadpool(without_vision, inbox, row)
                collection = json.loads(row["collection"])
                payload = {"kind": "read_images", "source_job_id": checked_id(collection["job_id"]),
                           "file_ids": [checked_id(image["id"]) for image in collection["images"]]}
            else:
                payload = {"kind": "collect", "url": url}
            await inbox.catalog.verify_brew(client, slot, writing=True)
            if not await run_in_threadpool(dispatch, inbox, row):
                return
            headers = {}
            if row["step"] == "read_images":
                with inbox.store.transaction(write=False) as db:
                    headers = operations.model_headers(db, row, "image.read")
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
                        pass
                return await run_in_threadpool(record, inbox, row, "failed", reason="result_invalid", retryable=True)
            if row["job_id"]:
                response = await client.post(path + "/retry", headers=headers)
            else:
                response = await client.post("/v1/jobs", json=payload, headers=headers)
            if row["step"] == "read_images":
                if response.status_code == 412:
                    raise DestinationChanged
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
            await run_in_threadpool(node_progress.note, inbox, row, job, "article")
            return await run_in_threadpool(record, inbox, row, "running", delay=2)
        if job["status"] == "failed" and row["step"] == "read_images":
            if job.get("error_code") == "DESTINATION_MISMATCH":
                raise DestinationChanged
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


def again(db, row):
    enqueue(db, row["run_id"], row["attempt"] + 1, row["step"])
    db.execute("UPDATE home_article_steps SET next_check=? WHERE run_id=? AND attempt=?",
               (time.time() + RESEND_DELAY, row["run_id"], row["attempt"] + 1))


def pause(inbox, row, exc, *, table="home_article_steps", active=active, update=update, again=again):
    """出错后的统一去向：能续就续，没受理就重发，结果不能用就报失败。不停下来等人核对。"""
    with inbox.store.transaction() as db:
        if not (current := active(db, row)):
            return
        changed = isinstance(exc, DestinationChanged)
        step = current["step"] if "step" in current.keys() else None
        if current["state"] == "dispatching" or changed:
            if current["job_id"] and not changed:
                # 重试的回执丢了。按原任务号读回，节点仍报失败时再由用户重试。
                return update(db, current, "running")
            # 解析是同步读取，节点不建任务，可以放心重做。
            reason = ("destination_changed" if changed else
                      "resolve_interrupted" if step in ("resolve", "refresh") else "submission_unknown")
            update(db, current, "failed", reason=reason, retryable=True)
            tried = db.execute(f"""SELECT count(*) FROM {table} WHERE run_id=? AND reason IN
                ('submission_unknown','resolve_interrupted','destination_changed')""", (row["run_id"],)).fetchone()[0]
            if tried <= RESENDS:
                again(db, current)
            elif step == "read_images":
                # 图片文字是附加内容，读不了不耽误正文入库。
                update(db, current, "publishing")
            return
        storage = current["reason"] in ("insufficient_storage", "storage_unavailable")
        full = (isinstance(exc, Rejected) and exc.status == 507
                or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
                or getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT))
        if full or isinstance(exc, (sqlite3.Error, OSError)):
            failures = current["failures"] if storage else 0
            reason = "insufficient_storage" if full else "storage_unavailable"
            return update(db, current, current["state"], reason=reason,
                          delay=min(300, 5 * 2 ** min(6, failures)), failures=failures + 1)
        temporary = isinstance(exc, (httpx.TransportError, TemporaryRead))
        failures = 0 if storage else current["failures"]
        if temporary and failures < 4:
            return update(db, current, current["state"], delay=2 ** failures, failures=failures + 1)
        if temporary or isinstance(exc, NodeUnready):
            # recovery 会在节点恢复后接着做。
            return update(db, current, "waiting", reason="node_unverified")
        if step == "read_images":
            return update(db, current, "publishing")
        update(db, current, "failed", reason="result_invalid", retryable=True)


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
