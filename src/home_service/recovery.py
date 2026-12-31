"""节点恢复后自动接着做。已受理的按原任务号读回，没派出的重新派出。"""

import asyncio
import logging
import sqlite3
import time

from fastapi.concurrency import run_in_threadpool

INTERVAL = 30
# read_interrupted、probe_interrupted 和 approval_required 是旧版留下的停顿原因。
STUCK = """((t.state='waiting' AND t.reason IN ('node_unverified','approval_required'))
    OR (t.state='failed' AND t.reason IN ('read_interrupted','probe_interrupted')))"""
LATEST = "t.attempt=(SELECT max(attempt) FROM {0} WHERE run_id=t.run_id)"

# 表、取消条件、未派出时退回的状态。派出后遇错会报失败或重发，因此没有任务号的等待一定没有派出。
SOURCES = (
    ("home_transcription_attempts",
     "NOT EXISTS (SELECT 1 FROM home_transcription_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "pending"),
    ("home_essay_attempts",
     "NOT EXISTS (SELECT 1 FROM home_essay_cancellations c WHERE c.run_id=t.run_id)", "queued"),
    ("home_jobs", "t.cancel_requested_at IS NULL", "queued"),
    ("home_article_steps",
     "NOT EXISTS (SELECT 1 FROM home_article_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "pending"),
    ("home_link_video",
     "NOT EXISTS (SELECT 1 FROM home_article_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "pending"),
)


def migrate(db):
    """旧版停下来等人核对的任务：受理不明的改为可重试的失败，取消中的改为已取消。"""
    for table, *_ in SOURCES:
        db.execute(f"UPDATE {table} SET state='failed', retryable=1 WHERE state='waiting' AND reason='submission_unknown'")
        db.execute(f"UPDATE {table} SET state='cancelled' WHERE state='waiting' AND reason='remote_cancel_unavailable'")


def resume(db, *, run_id=None):
    """恢复到期的运行。指定编号时是用户手动核对，不等间隔。"""
    now = time.time()
    for table, live, idle in SOURCES:
        due = "t.run_id=:run"
        if run_id is None:
            # 越久没有结果，查得越稀，避免对长期异常的任务反复读取节点。
            due = "t.next_check+max(:interval,min(3600,(:now-p.accepted_at)/20))<=:now"
        # failures 置为重试上限。仍读不到时立即回到原状态，等下一轮。
        db.execute(f"""UPDATE {table} SET state=CASE WHEN job_id IS NULL THEN :idle ELSE 'running' END,
                reason=NULL, retryable=0, failures=4, next_check=0
            WHERE (run_id,attempt) IN (SELECT t.run_id,t.attempt FROM {table} t
                JOIN home_inbox_plans p ON p.run_id=t.run_id
                WHERE {STUCK} AND {LATEST.format(table)} AND {live} AND {due})""",
                   {"idle": idle, "run": run_id, "now": now, "interval": INTERVAL})


def sweep(inbox):
    with inbox.store.transaction() as db:
        resume(db)


async def serve(inbox):
    while True:
        await asyncio.sleep(min(15, INTERVAL))
        try:
            await run_in_threadpool(sweep, inbox)
        except sqlite3.Error:
            logging.getLogger(__name__).warning("托管任务续查状态存储异常，请核对")
