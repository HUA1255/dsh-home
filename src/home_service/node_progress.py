"""节点回报的阶段、进度和标题。只供展示，不影响任务状态，认不出的值直接忽略。"""

import re

def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_node_progress (
        run_id TEXT, branch TEXT, attempt INTEGER NOT NULL, stage TEXT, progress REAL,
        title TEXT, part INTEGER, part_title TEXT, PRIMARY KEY(run_id,branch))""")


def line(value, limit=500):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def note(inbox, row, job, branch=""):
    """记下一次轮询的结果。同一次尝试内进度只增不减：节点下载完音频会重新排队，进度从零算起。"""
    stage, progress, source = job.get("stage"), job.get("progress"), job.get("source")
    if not isinstance(stage, str) or not re.fullmatch("[a-z_]{1,32}", stage):
        stage = None
    if type(progress) not in (int, float) or not 0 <= progress <= 1:
        progress = None
    source = source if isinstance(source, dict) else {}
    part = source.get("part")
    values = (row["run_id"], branch, row["attempt"], stage, progress, line(source.get("title")) or None,
              part if type(part) is int and part > 0 else None, line(source.get("part_title")) or None)
    if not any(value is not None for value in values[3:]):
        return
    with inbox.store.transaction() as db:
        db.execute("""INSERT INTO home_node_progress VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id,branch) DO UPDATE SET
                progress=CASE WHEN excluded.attempt>attempt THEN excluded.progress
                              ELSE max(coalesce(progress,excluded.progress),coalesce(excluded.progress,progress)) END,
                attempt=excluded.attempt, stage=excluded.stage, title=coalesce(excluded.title,title),
                part=coalesce(excluded.part,part), part_title=coalesce(excluded.part_title,part_title)
            WHERE excluded.attempt>=attempt""", values)


def view(db, run_id, attempt, status, branch=""):
    """运行状态里的可选字段。阶段和进度只在处理中返回，标题一直保留。"""
    row = db.execute("SELECT * FROM home_node_progress WHERE run_id=? AND branch=?", (run_id, branch)).fetchone()
    if not row:
        return {}
    keys = ["title", "part", "part_title"]
    if status == "running" and row["attempt"] == attempt:
        keys += ["stage", "progress"]
    return {key: row[key] for key in keys if row[key] is not None}
