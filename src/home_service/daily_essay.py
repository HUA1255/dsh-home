"""每日短文。设备打开后，每天当地时间 4 点由 home 建一次研究短文任务，关闭后不再建。"""

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StrictBool, model_validator

from . import managed_essay, operations
from .catalog import _version
from .identity import current_device
from .inbox import InboxRoute, apply
from .inbox_files import Rejected
from .management import Identifier

OPERATION = "research.essay"
HOUR = 4
CHECK_SECONDS = 30
HISTORY_SECONDS = 60 * 86400


class Daily(BaseModel, extra="forbid", strict=True):
    enabled: StrictBool
    target: Identifier | None = None
    timezone: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def check(self):
        if self.enabled:
            if not self.target or not self.timezone:
                raise ValueError
            try:
                ZoneInfo(self.timezone)
            except (OSError, ValueError, KeyError):
                raise ValueError from None
        elif self.target or self.timezone:
            raise ValueError
        return self


class DailyEssays:
    def __init__(self, inbox):
        self.inbox = inbox
        self.store = inbox.store
        with self.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_daily_essays (
                device_id TEXT PRIMARY KEY, target TEXT NOT NULL, timezone TEXT NOT NULL, enabled_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS home_daily_essay_runs (
                run_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, date TEXT NOT NULL, UNIQUE(device_id, date))""")

    def update(self, user, form):
        with self.store.transaction() as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            if not form.enabled:
                db.execute("DELETE FROM home_daily_essays WHERE device_id=?", (user.device_id,))
            else:
                if form.target not in user.targets:
                    raise Rejected()
                db.execute("INSERT OR REPLACE INTO home_daily_essays VALUES (?,?,?,?)",
                           (user.device_id, form.target, form.timezone, time.time()))
            return {"enabled": form.enabled}

    def view(self, user):
        """设备凭这里的日期把成稿放到对应的一天。"""
        with self.store.transaction(write=False) as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            enabled = db.execute("SELECT 1 FROM home_daily_essays WHERE device_id=?", (user.device_id,)).fetchone()
            rows = db.execute("""SELECT r.run_id, r.date, p.target, p.accepted_at FROM home_daily_essay_runs r
                JOIN home_inbox_plans p USING(run_id) WHERE r.device_id=? AND p.app=? AND p.accepted_at>?
                ORDER BY p.accepted_at DESC""", (user.device_id, user.app, time.time() - HISTORY_SECONDS)).fetchall()
            return {"enabled": bool(enabled), "runs": [dict(row) for row in rows if row["target"] in user.targets]}

    def run_due(self, now=None):
        now = time.time() if now is None else now
        with self.store.transaction(write=False) as db:
            devices = [row[0] for row in db.execute("SELECT device_id FROM home_daily_essays")]
        for device in devices:
            try:
                with self.store.transaction() as db:
                    self.create(db, device, now)
            except (Rejected, OSError, sqlite3.Error):
                logging.getLogger(__name__).warning("每日短文未能建立，稍后重试")

    def create(self, db, device, now):
        plan = db.execute("""SELECT * FROM home_daily_essays JOIN home_devices USING(device_id)
            WHERE device_id=?""", (device,)).fetchone()
        if not plan:
            return
        local = datetime.fromtimestamp(now, ZoneInfo(plan["timezone"]))
        due = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
        # 4 点后才打开的从第二天开始。4 点时没运行或节点未就绪的，当天恢复后补上。
        if local < due or plan["enabled_at"] > due.timestamp():
            return
        date, midnight = local.date().isoformat(), due.replace(hour=0).timestamp()
        # 当天已经写过的不再写，包括手动提交和失败的。
        if db.execute("SELECT 1 FROM home_daily_essay_runs WHERE device_id=? AND date=?", (device, date)).fetchone() or \
                db.execute("""SELECT 1 FROM home_inbox_plans WHERE device_id=? AND operation=? AND accepted_at>=?""",
                           (device, OPERATION, midnight)).fetchone():
            return
        user = current_device(db, plan["session_digest"])
        if not user or plan["target"] not in user.targets:
            return
        offer = next((op for op in operations.offers(db, self.inbox, user) if op["id"] == OPERATION), None)
        if not offer:
            return
        self.inbox.files.ensure_capacity(db)
        payload = json.dumps({"input": {"prompt": ""}, "options": {"avoid_titles": self.titles(db, device, now)}},
                             sort_keys=True)
        run_id = uuid.uuid4().hex
        self.store.bind_in(db, user, "run", run_id, target=plan["target"])
        row = db.execute("""INSERT INTO home_inbox_plans
            (plan_id, device_id, app, target, offer_revision, size, sha256, expires, digest, confirmed, ready,
             operation, payload, run_id, accepted_at) VALUES (?,?,?,?,?,0,?,?,'',1,1,?,?,?,?) RETURNING *""",
            (uuid.uuid4().hex, device, user.app, plan["target"], offer["offer_revision"], _version(payload), now,
             OPERATION, payload, run_id, now)).fetchone()
        operations.accept(db, self.inbox, row)
        managed_essay.accept(db, self.inbox, row)
        db.execute("INSERT INTO home_daily_essay_runs VALUES (?,?,?)", (run_id, device, date))

    @staticmethod
    def titles(db, device, now):
        """近期写过的标题，新的在前，再接上最近一次提交时设备给出的避重标题。"""
        rows = db.execute("""SELECT p.payload, o.content FROM home_inbox_plans p
            LEFT JOIN home_transcription_outputs o ON o.run_id=p.run_id AND o.role='references.json'
            WHERE p.device_id=? AND p.operation=? AND p.accepted_at>? ORDER BY p.accepted_at DESC""",
            (device, OPERATION, now - HISTORY_SECONDS)).fetchall()
        titles = [json.loads(row["content"])["title"] for row in rows if row["content"]]
        if rows:
            titles += json.loads(rows[0]["payload"])["options"].get("avoid_titles", [])
        return list(dict.fromkeys(filter(None, (" ".join(t.split()) for t in titles))))[:managed_essay.AVOID_TITLES_MAX]

    async def serve(self):
        while True:
            try:
                await run_in_threadpool(self.run_due)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("每日短文设置读取异常，请核对")
            await asyncio.sleep(CHECK_SECONDS)


def mount_daily_essays(device_app, inbox):
    inbox.daily_essays = DailyEssays(inbox)
    device = APIRouter(route_class=InboxRoute)

    @device.get("/daily-essay")
    def view(request: Request):
        return inbox.daily_essays.view(request.state.principal)

    @device.post("/daily-essay")
    async def update(request: Request):
        return await apply(request, Daily, inbox.daily_essays.update)

    device_app.include_router(device)
