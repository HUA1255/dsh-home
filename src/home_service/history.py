"""仅指定安装可读取旧录音表。既不推断归属，也不迁移旧任务。"""

import os
import re
import sqlite3
from contextlib import contextmanager

from fastapi import APIRouter, Request

from . import nas, originals
from .identity import current_device
from .inbox import InboxRoute
from .inbox_files import Rejected
from .webdav import WebDAV


@contextmanager
def authorized(store, owner, principal):
    if not owner or principal.device_id != owner:
        raise Rejected()
    with store.transaction(write=False) as db:
        db.execute("PRAGMA query_only=ON")
        if current_device(db, principal.session_digest) != principal:
            raise Rejected(401, "UNAUTHORIZED")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
        yield db


def rows(db, *, record_id=None, offset=0, limit=1):
    columns = {row[1] for row in db.execute("PRAGMA table_info(recordings)")}
    if not columns:
        return []
    # 仅投影需要的字段。旧版可能缺列，列表不载入整篇图文或带签名的资源链接。

    def extract(column, key):
        if column not in columns:
            return "NULL"
        return (f"CASE WHEN json_valid({column}) THEN CASE WHEN json_type({column}, '$.{key}')='text'"
                f" THEN json_extract({column}, '$.{key}') END END")

    fields = {"id": "id", "filename": "CASE WHEN length(CAST(filename AS BLOB))<=1024 THEN filename END", "created_at": "substr(created_at,1,64)",
              "linked": "coalesce(source_url,'') != ''" if "source_url" in columns else "0",
              "collected": "collected IS NOT NULL AND collected != ''" if "collected" in columns else "0",
              "kind": f"substr({extract('resolved', 'kind')},1,16)",
              "title": f"substr(coalesce({extract('collected', 'title')}, {extract('source_info', 'title')}, "
                       f"{extract('resolved', 'title')}),1,1024)"}
    if record_id is not None:
        for key in ("transcript_md", "transcript_srt", "summary", "image_text"):
            fields[key] = key if key in columns else "NULL"
        fields["note_text"] = f"coalesce({extract('collected', 'text')},{extract('collected', 'desc')})"
        fields["quote"] = extract("collected", "quote.text")
    projection = ", ".join(f"{expression} AS {name}" for name, expression in fields.items())
    if record_id is not None:
        return db.execute(f"SELECT {projection} FROM recordings WHERE id=?", (record_id,)).fetchall()
    return db.execute(f"SELECT {projection} FROM recordings ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                      (limit, offset)).fetchall()


def item(row):
    if not isinstance(row["id"], str) or not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", row["id"]):
        raise Rejected(404, "NOT_FOUND")
    kind = "recording"
    if row["collected"] or row["kind"] in ("mixed", "image", "article", "post"):
        kind = "note"
    elif row["linked"]:
        kind = "video"
    title = row["title"] or ("图文" if kind == "note" else "视频")
    if kind == "recording":
        title = row["filename"] if originals.safe_filename(row["filename"]) else "录音"
    # 新托管原件与旧录音共用 WebDAV 根目录，不允许旧编号进入新命名空间。
    has_audio = kind == "recording" and row["id"].lower() != nas.PREFIX.lower() and originals.safe_filename(row["filename"])
    return {"id": row["id"], "created_at": row["created_at"], "kind": kind,
            "has_audio": has_audio, "title": title}


def lookup(db, record_id):
    found = rows(db, record_id=record_id)
    if not found:
        raise Rejected(404, "NOT_FOUND")
    return found[0]


def mount_history(device, inbox):
    owner = os.getenv("HOME_HISTORY_DEVICE_ID")
    local = os.getenv("HOME_ORIGINALS_DIR")
    try:
        dav = WebDAV.load()
    except ValueError:
        dav = local = None  # 配置异常不能降级为读本地文件。
    remote = originals.RemoteCopy()
    router = APIRouter(route_class=InboxRoute)

    @router.get("/history")
    def listing(request: Request, offset: int = 0, limit: int = 50):
        with authorized(inbox.store, owner, request.state.principal) as db:
            if not 0 <= offset <= 2**31 - 1 or not 1 <= limit <= 100:
                raise Rejected(400, "INVALID_REQUEST")
            batch = rows(db, offset=offset, limit=limit + 1)
            return {"items": [item(row) for row in batch[:limit]],
                    "next_offset": offset + limit if len(batch) > limit else None}

    @router.get("/history/{record_id}")
    def detail(request: Request, record_id: str):
        with authorized(inbox.store, owner, request.state.principal) as db:
            row = lookup(db, record_id)
            text = row["note_text"]
            if row["quote"]:
                quote = "\n".join("> " + line for line in row["quote"].splitlines())
                text = f"{text}\n\n{quote}" if text else quote
            return {**item(row), "markdown": row["transcript_md"], "srt": row["transcript_srt"],
                    "summary": row["summary"], "image_text": row["image_text"], "note_text": text}

    @router.get("/history/{record_id}/audio")
    def audio(request: Request, record_id: str):
        principal = request.state.principal
        requested = request.headers.get("range")

        def recheck():
            with authorized(inbox.store, owner, principal):
                pass

        with authorized(inbox.store, owner, principal) as db:
            row = lookup(db, record_id)
            if not item(row)["has_audio"]:
                raise Rejected(404, "NOT_FOUND")
            if dav and not inbox.guard.independent_token(dav.password.strip(), "HOME_WEBDAV_PASSWORD", db=db):
                raise Rejected(503, "HISTORY_UNAVAILABLE")
        if dav:
            def load():
                return originals.remote_audio(dav, row["id"], row["filename"], recheck)

            stream = remote.open((row["id"], row["filename"]), load) if requested else load()
        else:
            stream = originals.local_audio(local, row["id"], row["filename"])
        return originals.download(stream, recheck, requested=requested)

    device.include_router(router)
