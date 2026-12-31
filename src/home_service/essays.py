"""essay 任务：把「写一篇带出处的短文」转交给 Brew，记进度、取回结果。

home 只做转交和记账：不调模型、不检索，也不管调用方拿文章做什么。
Brew 的契约见 brew 的 openapi.json（EssayJobRequest / EssayResult）。

- 每条记录落 SQLite（和录音同一个库文件，单独一张表），服务重启后接着等同一个 Brew 任务；
  还没提交上去（提交前就重启了）的重新提交。
- 成功或失败后登记清理，只有兼容入口会尝试删除 Brew 任务。失败时 home 记下错误码，重试由 Beer 重新 POST。
- 结束的记录保留 7 天后清理。
"""

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import node_access
from .beebox import CANCELLED, FAILED, SUCCEEDED
from .brew import BrewClient, BrewError, hint
from .store import init_cleanup, record_cleanup

log = logging.getLogger(__name__)

RUNNING = "running"
PROMPT_MAX = 200          # Brew EssayJobRequest.prompt 的 maxLength
AVOID_TITLES_MAX = 100    # Brew EssayJobRequest.avoid_titles 的 maxItems
KEEP_DAYS = 7
# 轮询时连不上 Brew 先等一等再试，连续这么多次都连不上才算失败（文章要写几分钟，不因为一次网络抖动就放弃）
UNREACHABLE_TRIES = 10

_COLUMNS = {
    "id": "TEXT PRIMARY KEY",
    "status": "TEXT NOT NULL",       # running / succeeded / failed
    "prompt": "TEXT NOT NULL",
    "avoid_titles": "TEXT NOT NULL",  # JSON 数组
    "brew_job_id": "TEXT",           # 提交成功后才有
    "error_code": "TEXT",
    "error": "TEXT",
    "retryable": "INTEGER",
    "result": "TEXT",                # Brew 的 EssayResult（JSON）
    "created_at": "TEXT NOT NULL",
    "updated_at": "TEXT NOT NULL",
    "finished_at": "TEXT",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


class InvalidEssayRequest(ValueError):
    pass


def parse_request(payload: dict) -> tuple[str, list[str]]:
    """校验 POST /essays 的请求体，返回 (prompt, avoid_titles)。限制和 Brew 一致，在 home 先拦下。"""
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


class EssayStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        cols = ", ".join(f"{k} {v}" for k, v in _COLUMNS.items())
        self._db.execute(f"CREATE TABLE IF NOT EXISTS essays ({cols})")
        init_cleanup(self._db)

    def close(self) -> None:
        self._db.close()

    def create(self, prompt: str, avoid_titles: list[str]) -> dict:
        essay_id = uuid.uuid4().hex
        now = _now().isoformat(timespec="seconds")
        with self._lock:
            self._db.execute(
                "INSERT INTO essays (id, status, prompt, avoid_titles, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (essay_id, RUNNING, prompt, json.dumps(avoid_titles, ensure_ascii=False), now, now),
            )
        return self.get(essay_id)

    def get(self, essay_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM essays WHERE id = ?", (essay_id,)).fetchone()
        return dict(row) if row else None

    def running(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM essays WHERE status = ?", (RUNNING,)).fetchall()
        return [dict(r) for r in rows]

    def update(self, essay_id: str, *, cleanup_status: str = "unconfirmed", **fields):
        now = _now().isoformat(timespec="seconds")
        fields["updated_at"] = now
        if fields.get("status") in (SUCCEEDED, FAILED):
            fields["finished_at"] = now
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(f"UPDATE essays SET {sets} WHERE id=? RETURNING brew_job_id",
                                   (*fields.values(), essay_id)).fetchone()
            if "finished_at" in fields and row and (job_id := row["brew_job_id"]):
                return job_id, record_cleanup(self._db, "brew", job_id, cleanup_status)

    def delete(self, essay_id: str, cleanup_status: str):
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("DELETE FROM essays WHERE id=? RETURNING status, brew_job_id",
                                   (essay_id,)).fetchone()
            if row and (job_id := row["brew_job_id"]):
                if row["status"] == RUNNING:
                    return job_id, record_cleanup(self._db, "brew", job_id, cleanup_status)
                self._retain_legacy_job(job_id)

    def purge(self, now: datetime | None = None) -> int:
        """删掉结束超过 7 天的记录，返回删了几条。"""
        cutoff = ((now or _now()) - timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            rows = self._db.execute("DELETE FROM essays WHERE finished_at < ? RETURNING brew_job_id",
                                    (cutoff,)).fetchall()
            for row in rows:
                if job_id := row["brew_job_id"]:
                    self._retain_legacy_job(job_id)
            return len(rows)

    def _retain_legacy_job(self, job_id: str) -> None:
        """只在删除终态行的事务内补记升级前遗漏的编号，不重新请求删除。"""
        recorded = self._db.execute("SELECT 1 FROM home_node_cleanup WHERE node='brew' AND job_id=? LIMIT 1",
                                    (job_id,)).fetchone()
        if not recorded:
            record_cleanup(self._db, "brew", job_id, "unconfirmed")


def view(row: dict) -> dict:
    """GET /essays/{id} 的视图；result 原样是 Brew 的 EssayResult。"""
    out = {"id": row["id"], "status": row["status"]}
    if row["status"] == FAILED:
        out |= {"error_code": row["error_code"], "error": row["error"], "retryable": bool(row["retryable"])}
    if row["status"] == SUCCEEDED:
        out["result"] = json.loads(row["result"])
    return out


class Essays:
    """在后台等 Brew 的 essay 任务。每条记录一个 asyncio 任务。"""

    def __init__(self, store: EssayStore, brew: BrewClient, poll_interval: float):
        self.store = store
        self.brew = brew
        self.poll_interval = poll_interval
        self._tasks: dict[str, asyncio.Task] = {}

    def start(self, essay_id: str) -> None:
        task = self._tasks.get(essay_id)
        if task is None or task.done():
            self._tasks[essay_id] = asyncio.create_task(self._run(essay_id))

    def resume_unfinished(self) -> None:
        for row in self.store.running():
            self.start(row["id"])

    async def shutdown(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def wait(self, essay_id: str) -> None:
        task = self._tasks.get(essay_id)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def remove(self, essay_id: str) -> None:
        """DELETE /essays/{id}：停掉后台任务、删本地记录并登记 Brew 清理。"""
        task = self._tasks.pop(essay_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        event = self.store.delete(essay_id, node_access.cleanup_status(self.brew))
        if event:
            await self._drop(*event)

    async def _run(self, essay_id: str) -> None:
        row = self.store.get(essay_id)
        if row is None or row["status"] != RUNNING:
            return
        job_id = row["brew_job_id"]
        try:
            if not job_id:
                payload = {"kind": "essay", "avoid_titles": json.loads(row["avoid_titles"])}
                if row["prompt"]:
                    payload["prompt"] = row["prompt"]
                job_id = (await self.brew.submit(payload))["id"]
                self.store.update(essay_id, brew_job_id=job_id)
            await self._wait(job_id)
            result = await self.brew.result(job_id)
        except BrewError as e:
            outcome = dict(status=FAILED, error_code=e.code, error=e.message, retryable=int(e.retryable))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - 意外错误也要落成失败，不能让记录一直 running
            log.exception("essay %s 出错", essay_id)
            outcome = dict(status=FAILED, error_code="INTERNAL_ERROR",
                           error=hint("INTERNAL_ERROR", str(e) or type(e).__name__), retryable=1)
        else:
            outcome = dict(status=SUCCEEDED, result=json.dumps(result, ensure_ascii=False),
                           error_code=None, error=None, retryable=None)
        # 首次保存任务号失败时，仍把已受理的编号与失败状态一同落盘。
        event = self.store.update(essay_id, brew_job_id=job_id,
                                  cleanup_status=node_access.cleanup_status(self.brew), **outcome)
        if event:
            await self._drop(*event)

    async def _wait(self, job_id: str) -> None:
        """轮询到任务结束。连不上 Brew 时等一会儿再试，连续 UNREACHABLE_TRIES 次才放弃。"""
        misses = 0
        while True:
            try:
                job = await self.brew.get_job(job_id)
            except BrewError as e:
                if e.code != "BREW_UNREACHABLE":
                    raise
                misses += 1
                if misses >= UNREACHABLE_TRIES:
                    raise
                await asyncio.sleep(self.poll_interval * 5)
                continue
            misses = 0
            status = job.get("status")
            if status == FAILED:
                code = job.get("error_code") or "TASK_FAILED"
                raise BrewError(code, hint(code, job.get("error")), retryable=bool(job.get("retryable")))
            if status == CANCELLED:
                raise BrewError("TASK_CANCELLED", hint("TASK_CANCELLED"), retryable=True)
            if status == SUCCEEDED:
                return
            await asyncio.sleep(self.poll_interval)

    async def _drop(self, job_id: str, event_id: int) -> None:
        try:
            await self.brew.delete_job(job_id, event_id=event_id)
        except BrewError as e:
            log.warning("删除 Brew essay 任务 %s 失败：%s", job_id, e.message)
