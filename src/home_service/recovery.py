"""按原任务号低频续查。只恢复已受理或确定没有派出的步骤，受理未知一律不动。"""

import asyncio
import logging
import sqlite3
import time

from fastapi.concurrency import run_in_threadpool

INTERVAL = 120
WINDOW = 7 * 86400
STUCK = "((t.state='waiting' AND t.reason='node_unverified') OR (t.state='failed' AND t.reason='read_interrupted'))"
LATEST = "t.attempt=(SELECT max(attempt) FROM {0} WHERE run_id=t.run_id)"

# 表、取消条件、可直接续查的条件、未派出时退回的状态。
# 前三类在写入派单意图后遇错只会记作 submission_unknown，因此没有任务号的 node_unverified 一定没有派出。
SOURCES = (
    ("home_transcription_attempts",
     "NOT EXISTS (SELECT 1 FROM home_transcription_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "t.job_id IS NOT NULL", "pending"),
    ("home_essay_attempts",
     "NOT EXISTS (SELECT 1 FROM home_essay_cancellations c WHERE c.run_id=t.run_id)",
     "t.job_id IS NOT NULL", "queued"),
    ("home_jobs", "t.cancel_requested_at IS NULL", "t.job_id IS NOT NULL", "queued"),
    ("home_article_steps",
     "NOT EXISTS (SELECT 1 FROM home_article_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "(t.job_id IS NOT NULL OR t.step='images')", None),
    ("home_link_video",
     "NOT EXISTS (SELECT 1 FROM home_article_runs r WHERE r.run_id=t.run_id AND r.cancel_requested_at IS NOT NULL)",
     "(t.job_id IS NOT NULL AND t.step='transcription')", None),
)


def resume(db, *, run_id=None):
    """恢复到期的运行。指定编号时是用户手动核对，不等间隔，也不受时限约束。"""
    now = time.time()
    for table, live, readable, idle in SOURCES:
        due = "t.run_id=:run"
        if run_id is None:
            # 越久没有结果，查得越稀，避免对长期异常的任务反复读取节点。
            due = """p.accepted_at>:now-:window
                AND t.next_check+max(:interval,(:now-p.accepted_at)/20)<=:now"""
        ready = readable if idle is None else f"({readable} OR t.state='waiting')"
        # failures 置为重试上限。仍读不到时立即回到原状态，等下一轮。
        db.execute(f"""UPDATE {table} SET state=CASE WHEN job_id IS NULL AND :idle IS NOT NULL THEN :idle ELSE 'running' END,
                reason=NULL, retryable=0, failures=4, next_check=0
            WHERE (run_id,attempt) IN (SELECT t.run_id,t.attempt FROM {table} t
                JOIN home_inbox_plans p ON p.run_id=t.run_id
                WHERE {STUCK} AND {LATEST.format(table)} AND {live} AND {ready} AND {due})""",
                   {"idle": idle, "run": run_id, "now": now, "window": WINDOW, "interval": INTERVAL})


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
