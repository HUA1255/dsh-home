"""发通知：交给发信服务。

POST {HOME_NOTIFY_URL}/notifications { subject, markdown, ref }，Bearer 是 HOME_NOTIFY_TOKEN。
发信服务回 2xx（status 为 sent 或 pending）就算发出：pending 由它自己重试，home 不排队、不重试、不去重。
连不上、超时、非 2xx 都抛 NotifyError，message 是中文说明，调用方记进 mail_error。
没配 URL 或 token 时 configured 为假，调用方跳过发通知。
"""

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.concurrency import run_in_threadpool

TIMEOUT_SECONDS = 30.0
BEIJING = timezone(timedelta(hours=8))
WEEKDAYS = "一二三四五六日"


def beijing_time(moment: datetime) -> str:
    """「2026 年 11 月 28 日（周六）14:32」，跟发信服务的写法一致。"""
    t = moment.astimezone(BEIJING)
    return f"{t.year} 年 {t.month} 月 {t.day} 日（周{WEEKDAYS[t.weekday()]}）{t:%H:%M}"


def info_list(rows: list[tuple[str, str | None]]) -> str:
    """Markdown 开头的「- 键：值」信息列表，发信服务把它排成信息小表；值为空的项不写。"""
    return "\n".join(f"- {key}：{value}" for key, value in rows if value)


class NotifyError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class Notifier:
    def __init__(self, base_url: str = "", token: str = "",
                 transport: httpx.AsyncBaseTransport | None = None):
        self.base_url, self.token, self.transport = base_url.rstrip("/"), token, transport

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.token)

    async def send(self, subject: str, markdown: str, ref: str | None = None) -> None:
        """发一条通知；发信服务回 2xx 就返回，否则抛 NotifyError。"""
        payload = {"subject": subject, "markdown": markdown}
        if ref:
            payload["ref"] = ref
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=TIMEOUT_SECONDS) as client:
                r = await client.post(f"{self.base_url}/notifications", json=payload,
                                      headers={"Authorization": f"Bearer {self.token}"})
        except httpx.TimeoutException as e:
            raise NotifyError(f"发信服务超时（{TIMEOUT_SECONDS:.0f} 秒）") from e
        except httpx.HTTPError as e:
            raise NotifyError(f"连不上发信服务：{e}") from e
        if not r.is_success:
            raise NotifyError(f"发信服务拒收（HTTP {r.status_code}）：{_reason(r)}")


def _reason(r: httpx.Response) -> str:
    """发信服务的错误体是 { error: { code, message } }，message 是中文；读不出来就用响应原文。"""
    try:
        error = r.json().get("error") or {}
        message = error.get("message") or error.get("code")
    except (ValueError, AttributeError):
        message = None
    return message or r.text[:200] or "没有说明"


class ManagedNotifications:
    """提交时固定通知目的地。只发完成提示，发信服务不保证按 ref 去重。"""

    def __init__(self, inbox):
        self.inbox = inbox
        self.url = os.environ.get("HOME_NOTIFY_URL", "").strip().rstrip("/")
        self.token = os.environ.get("HOME_NOTIFY_TOKEN", "").strip()
        self.enabled = os.environ.get("HOME_MANAGED_NOTIFY_ENABLED") == "1"
        self.destination = hashlib.sha256((self.url + "\0" + self.token).encode()).digest()
        with inbox.store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_run_notifications (
                run_id TEXT PRIMARY KEY, ref TEXT NOT NULL UNIQUE, destination BLOB NOT NULL,
                state TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS pending_notice ON home_run_notifications(state)
                          WHERE state='pending'""")
            # 上一次可能已交给服务，丢响应不可自动补发。
            db.execute("UPDATE home_run_notifications SET state='unknown' WHERE state='sending'")

    def prepare(self, db, run_id):
        db.execute("INSERT INTO home_run_notifications VALUES (?, ?, ?, ?)",
                   (run_id, uuid.uuid4().hex, self.destination, "waiting" if self.enabled else "disabled"))

    @staticmethod
    def enqueue(db, run_id):
        db.execute("UPDATE home_run_notifications SET state='pending' WHERE run_id=? AND state='waiting'", (run_id,))

    @staticmethod
    def status(db, run_id):
        row = db.execute("SELECT state FROM home_run_notifications WHERE run_id=?", (run_id,)).fetchone()
        return row["state"] if row else "disabled"

    def allowed(self, db, row):
        from . import transcription, voice_node

        if not self.enabled or self.destination != row["destination"]:
            return False
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?", self.url):
            return False
        try:
            url = httpx.URL(self.url)
            if not url.host or url.port == 0 or (url.port or 443) > 65535:
                return False
        except (ValueError, httpx.InvalidURL):
            return False
        guard = self.inbox.guard
        if (not re.fullmatch(r"[!-~]{1,256}", self.token) or guard.node_token_reused(self.token)
                or self.token == os.environ.get("HOME_ACCESS_KEY", "").strip()
                or guard.matches(db, self.token, include_nodes=False)):
            return False
        try:
            return transcription.authorized(self.inbox, db, row)
        except voice_node.Unverified:
            return False

    def take(self):
        with self.inbox.store.transaction() as db:
            row = db.execute("""SELECT * FROM home_run_notifications n
                JOIN home_inbox_plans USING(run_id) JOIN home_transcription_runs USING(run_id)
                JOIN home_original_deliveries d USING(run_id,device_id,target)
                WHERE n.state='pending' ORDER BY n.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            try:
                allowed = row["expires_at"] > time.time() and self.allowed(db, row)
            except sqlite3.Error:
                raise  # 存储故障由外层回滚并重试，尚未登记发送意图。
            except Exception as error:  # 授权异常只阻断本条，避免取消同组的转写和巡检。
                logging.getLogger(__name__).error("托管通知授权核对异常，已阻止发送 (%s)", type(error).__name__)
                allowed = False
            db.execute("UPDATE home_run_notifications SET state=? WHERE run_id=?",
                       ("sending" if allowed else "blocked", row["run_id"]))
            return row if allowed else None

    def finish(self, row, state):
        with self.inbox.store.transaction() as db:
            db.execute("UPDATE home_run_notifications SET state=? WHERE run_id=? AND state='sending'",
                       (state, row["run_id"]))

    async def serve(self):
        while True:
            try:
                if row := await run_in_threadpool(self.take):
                    try:
                        notifier = Notifier(self.url, self.token, httpx.AsyncHTTPTransport(trust_env=False))
                        await notifier.send("录音转写已完成", "请在已授权的设备上查看交付。", row["ref"])
                    except NotifyError as error:
                        state = "unknown" if isinstance(error.__cause__, httpx.HTTPError) else "failed"
                    except Exception as error:  # 发送可能已经发生，不能重发或中断同组任务。
                        logging.getLogger(__name__).warning("托管通知发送结果未知 (%s)", type(error).__name__)
                        state = "unknown"
                    else:
                        state = "accepted"
                    await run_in_threadpool(self.finish, row, state)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("托管通知状态存储异常，请核对")
            await asyncio.sleep(.25)
