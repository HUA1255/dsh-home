"""单节点任务。提交途中断线时先查有没有受理，没有就重发，最多两次。"""

import asyncio
import logging
import re
import sqlite3
import time

import httpx
from fastapi.concurrency import run_in_threadpool

from . import article, node_access, node_progress, registry
from .inbox_files import Rejected

ACTIVE = ("queued", "dispatching", "running")
JOB_ID = r"[A-Za-z0-9_-]{1,128}"
LATEST = """SELECT * FROM home_jobs j JOIN home_inbox_plans USING(run_id)
    WHERE j.attempt=(SELECT max(attempt) FROM home_jobs WHERE run_id=j.run_id)"""


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_jobs (
        run_id TEXT, attempt INTEGER, state TEXT NOT NULL, job_id TEXT, reason TEXT,
        retryable INTEGER DEFAULT 0, next_check REAL DEFAULT 0, failures INTEGER DEFAULT 0,
        cancel_requested_at REAL, previous_reason TEXT, PRIMARY KEY(run_id,attempt))""")
    db.execute("""CREATE INDEX IF NOT EXISTS home_jobs_due ON home_jobs(next_check)
        WHERE state IN ('queued','dispatching','running')""")


def accept(db, inbox, row):
    db.execute("INSERT INTO home_jobs(run_id,attempt,state) VALUES (?,1,'queued')", (row["run_id"],))


def current(db, row):
    return db.execute(LATEST + " AND run_id=?", (row["run_id"],)).fetchone()


def active(db, row):
    task = current(db, row)
    if task["attempt"] == row["attempt"] and task["state"] in ACTIVE:
        return task


def update(db, row, state, *, reason=None, job_id=None, retryable=False, delay=0, failures=0):
    db.execute("""UPDATE home_jobs SET state=?, reason=?, job_id=coalesce(?,job_id),
        retryable=?, next_check=?, failures=? WHERE run_id=? AND attempt=?""",
        (state, reason, job_id, retryable, time.time() + delay, failures, row["run_id"], row["attempt"]))


def insert(db, run_id, attempt, job_id=None, delay=0):
    db.execute("INSERT INTO home_jobs(run_id,attempt,state,job_id,next_check) VALUES (?,?,'queued',?,?)",
               (run_id, attempt, job_id, time.time() + delay))


def again(db, row):
    insert(db, row["run_id"], row["attempt"] + 1, delay=article.RESEND_DELAY)


class NodeJob:
    """子类只描述节点、请求体、来源核对和成果，状态推进在这里统一处理。"""

    operation: str
    capability: str
    node: str
    kind: str
    step: str
    primary: str

    def request(self, inbox, row):
        """返回提交给节点的 JSON。在写入派单意图前调用，可以读取本地文件。"""
        raise NotImplementedError

    def check(self, row, job):
        """核对节点回传的任务确实来自本次提交。"""

    def failure(self, job):
        return self.step + "_failed"

    async def adopt(self, inbox, row, client):
        """重发前查找节点其实已经受理的任务，返回编号。节点不提供来源时直接重发。"""

    def refusal(self, response):
        """节点明确没有建单时返回原因。"""

    async def collect(self, row, read, path):
        """返回 (files, media, source, missing)。内容不可用时返回失败原因。"""
        raise NotImplementedError

    def progress(self, db, row):
        task = current(db, row)
        state = task["state"]
        result = dict(step=self.step, attempt=task["attempt"], retryable=bool(task["retryable"]),
                      status="running" if state == "dispatching" else state)
        for key in ("reason", "cancel_requested_at", "previous_reason"):
            if task[key] is not None:
                result[key] = task[key]
        if result["status"] in ("queued", "running"):
            result["poll_after_seconds"] = 3
        return result | node_progress.view(db, row["run_id"], task["attempt"], result["status"])

    def control(self, db, inbox, row, retry):
        task = current(db, row)
        if retry is not None:
            if retry.attempt != task["attempt"] or task["state"] != "failed" or not task["retryable"]:
                raise Rejected(409, "NOT_RETRYABLE")
            insert(db, row["run_id"], task["attempt"] + 1,
                   None if task["reason"] in article.FRESH else task["job_id"])
            return
        if task["state"] == "succeeded":
            raise Rejected(409, "ALREADY_COMPLETED")
        if task["cancel_requested_at"] is not None:
            return
        db.execute("""UPDATE home_jobs SET cancel_requested_at=?, previous_reason=reason
            WHERE run_id=? AND attempt=?""", (time.time(), row["run_id"], task["attempt"]))
        remote = task["state"] in ("running", "dispatching") or (task["job_id"] and task["state"] == "waiting")
        update(db, task, "cancelled", reason="remote_cancel_unavailable" if remote else None)

    def due(self, inbox):
        with inbox.store.transaction(write=False) as db:
            return db.execute(LATEST + """ AND operation=? AND state IN ('queued','dispatching','running')
                AND next_check<=? ORDER BY next_check LIMIT 16""", (self.operation, time.time())).fetchall()

    def dispatch(self, inbox, row):
        from . import operations

        with inbox.store.transaction() as db:
            task = active(db, row)
            if not task or task["state"] != "queued":
                return
            if not operations.authorized(db, inbox, row):
                update(db, row, "waiting", reason="node_unverified")
                return
            operations.adopt(db, inbox, row)
            headers = (operations.model_headers(db, row, self.capability)
                       if self.capability in registry.MODEL_HEADERS else {})
            update(db, row, "dispatching")
            return headers

    def record(self, inbox, row, state, *, output=None, **fields):
        with inbox.store.transaction() as db:
            if not active(db, row):
                # 受理响应晚于取消，只留核对证据，不恢复运行。
                if fields.get("job_id"):
                    db.execute("""UPDATE home_jobs SET job_id=? WHERE run_id=? AND attempt=? AND job_id IS NULL""",
                               (fields["job_id"], row["run_id"], row["attempt"]))
                return
            if output:
                files, media, source, missing = output
                inbox.files.ensure_capacity(db, sum(map(len, files.values())))
                inbox.deliveries.publish(db, row, files, media, source, missing)
            update(db, row, state, **fields)

    def view(self, row, response, created=False):
        if response.status_code != (201 if created else 200):
            raise registry.Unverified
        job = response.json()
        if (job["kind"] != self.kind or not isinstance(job["id"], str) or not re.fullmatch(JOB_ID, job["id"])
                or (row["job_id"] and job["id"] != row["job_id"]) or type(job["retryable"]) is not bool
                or job["status"] not in ("queued", "running", "failed", "cancelled", "succeeded")):
            raise registry.Unverified
        self.check(row, job)
        return job

    async def verify(self, inbox, client, slot, *, writing):
        check = inbox.catalog.verify_brew if self.node == "brew" else inbox.catalog.verify_voice
        await check(client, slot, writing=writing)

    async def process(self, inbox, row):
        from . import operations

        if row["state"] == "dispatching":
            raise registry.Unverified  # 上次进程在提交途中中断，由 pause 续接。
        with inbox.store.transaction(write=False) as db:
            slot = operations.node_slot(db, inbox, row, self.node)
        async with node_access.connect(slot, on_denied=inbox.catalog.business_denied) as client:
            async def read(path, *, optional=False):
                await self.verify(inbox, client, slot, writing=False)
                with inbox.store.transaction(write=False) as db:
                    if not active(db, row):
                        raise registry.Unverified
                # 实例核验失败必须停止。只有可选成果自身的读取失败才由调用方记为缺失。
                response = await client.get(path)
                return response if optional else registry.check_read(response)

            job = None
            if job_id := row["job_id"]:
                if not re.fullmatch(JOB_ID, job_id):
                    raise registry.Unverified
                path = f"/v1/jobs/{job_id}"
                job = self.view(row, await read(path))
                if job["status"] == "failed" and job.get("error_code") == "DESTINATION_MISMATCH":
                    raise registry.DestinationChanged
            elif row["state"] != "queued":
                raise registry.Unverified
            if row["state"] == "queued" and (not job or (job["status"] == "failed" and job["retryable"])):
                body = None if job else await run_in_threadpool(self.request, inbox, row)
                await self.verify(inbox, client, slot, writing=True)
                if row["attempt"] > 1 and not job and (known := await self.adopt(inbox, row, client)):
                    await run_in_threadpool(self.record, inbox, row, "running", job_id=known)
                    return
                headers = await run_in_threadpool(self.dispatch, inbox, row)
                if headers is None:
                    return
                if job:
                    response = await client.post(path + "/retry", headers=headers)
                else:
                    response = await client.post("/v1/jobs", headers=headers, json=body)
                if self.node == "brew" and response.status_code == 412:
                    raise registry.DestinationChanged
                if not job and (reason := self.refusal(response)):
                    await run_in_threadpool(self.record, inbox, row, "failed", reason=reason)
                    return
                job = self.view(row, response, created=not job)
                if job["status"] == "failed" and job.get("error_code") == "DESTINATION_MISMATCH":
                    raise registry.DestinationChanged
                await run_in_threadpool(self.record, inbox, row, "running", job_id=job["id"])
                return
            if job["status"] in ("queued", "running"):
                await run_in_threadpool(node_progress.note, inbox, row, job)
                await run_in_threadpool(self.record, inbox, row, "running", delay=3)
            elif job["status"] == "failed":
                await run_in_threadpool(self.record, inbox, row, "failed", reason=self.failure(job),
                                        retryable=job["retryable"])
            elif job["status"] == "cancelled":
                await run_in_threadpool(self.record, inbox, row, "cancelled")
            else:
                output = await self.collect(row, read, path)
                if isinstance(output, str):
                    await run_in_threadpool(self.record, inbox, row, "failed", reason=output)
                else:
                    await run_in_threadpool(self.record, inbox, row, "succeeded", output=output)

    async def advance(self, inbox, row):
        try:
            await self.process(inbox, row)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError,
                registry.Unverified, Rejected, OSError, RecursionError, sqlite3.Error) as exc:
            await run_in_threadpool(article.pause, inbox, row, exc, table="home_jobs",
                                    active=active, update=update, again=again)

    async def serve(self, inbox):
        while True:
            delay = .25
            try:
                for row in await run_in_threadpool(self.due, inbox):
                    await self.advance(inbox, row)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("托管任务状态存储异常，请核对")
                delay = 5
            await asyncio.sleep(delay)
