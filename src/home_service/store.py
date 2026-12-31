"""录音记录的持久化（SQLite）。每一步状态变化都立刻落库，进程重启后可续跑。"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

# 五步进度：上传 → 排队 → 转写 → 摘要 → 入库
STEPS = [("upload", "上传"), ("queue", "排队"), ("transcribe", "转写"), ("summarize", "摘要"), ("store", "入库")]
STEP_KEYS = [k for k, _ in STEPS]
# 要先解析的链接（小红书）多一步「解析」，排在「上传」之后。建记录时只有「上传」「解析」两步，
# 解析出视频后再补上后面的步骤（resolve 返回之前不知道要走哪条流程）
RESOLVE_STEP = ("resolve", "解析")
# 小红书图文、混合笔记解析后补上「抓取」「读图」（Brew collect → read_images）；
# 混合笔记还有「排队」「转写」，和抓取、读图并行
NOTE_STEPS = [("collect", "抓取"), ("read_images", "读图")]
ALL_STEPS = [STEPS[0], RESOLVE_STEP, *NOTE_STEPS, *STEPS[1:]]
ALL_STEP_KEYS = [k for k, _ in ALL_STEPS]

# 视频链接的文字来源选择：asr 本地转录（默认）；platform 平台字幕优先，没有字幕再本地转录
PREFER_ASR = "asr"
PREFER_PLATFORM = "platform"
VIDEO_PREFERS = (PREFER_ASR, PREFER_PLATFORM)

_COLUMNS = {
    "id": "TEXT PRIMARY KEY",
    "filename": "TEXT NOT NULL",
    "original_path": "TEXT NOT NULL",
    "created_at": "TEXT NOT NULL",
    "updated_at": "TEXT NOT NULL",
    "steps": "TEXT NOT NULL",
    # asr_* 列名沿用旧库；切到 BeeBox 后存的是 /v1 任务的 id、公开状态和 stage
    "asr_task_id": "TEXT",
    "asr_result_id": "TEXT",   # 与导出文字稿一起保存的 BeeBox result.job_id，旧任务为 NULL
    "asr_status": "TEXT",
    "asr_stage": "TEXT",
    "progress": "REAL",
    "error_code": "TEXT",
    "error": "TEXT",
    "retryable": "INTEGER",      # 最近一次失败能否重试（1 / 0；没失败为 NULL）
    "source_url": "TEXT",        # 视频链接任务的原链接；录音为 NULL
    "source_info": "TEXT",       # BeeBox 结果里的 source（JSON）：文字来源、标题、作者、时长、原链接
    # 视频链接的文字来源选择：asr（本地转录）/ platform（平台字幕，没有再本地转录）；
    # 录音和升级前的旧视频记录为 NULL（按原来的「字幕优先」处理）
    "prefer": "TEXT",
    # Brew resolve 的结果（JSON）：kind、video_url、title、author、canonical_url；只有小红书链接有
    "resolved": "TEXT",
    # 小红书图文、混合笔记：Brew collect 任务 id（Beer 取原图要用，入库后才删）、
    # collect 结果（JSON：正文 desc、元数据、files）、read_images 的 material（图上文字）
    "brew_job_id": "TEXT",
    "collected": "TEXT",
    "image_text": "TEXT",
    "transcript_md": "TEXT",
    "transcript_srt": "TEXT",
    "requires_summary": "INTEGER",  # 建单时是否启用摘要。迁移前的任务为 NULL
    "summary": "TEXT",
    "summary_type": "TEXT",
    "mail_error": "TEXT",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_cleanup(db):
    # 旧调用方确认入库或删除本地记录，不代表节点已清理。保留独立清理记录。
    db.execute("""CREATE TABLE IF NOT EXISTS home_node_cleanup (
        event_id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL, node TEXT NOT NULL,
        job_id TEXT NOT NULL, status TEXT NOT NULL, policy TEXT NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS home_node_cleanup_job ON home_node_cleanup(node,job_id)")


def record_cleanup(db, node, job_id, status):
    """由调用方持锁，删除本地记录时与其共用事务。"""
    return db.execute("""INSERT INTO home_node_cleanup(recorded_at,node,job_id,status,policy)
        VALUES(?,?,?,?, 'node_retention')""", (_now(), node, job_id, status)).lastrowid


class Store:
    def __init__(self, path: Path, *, requires_summary: bool = False):
        self._requires_summary = requires_summary
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        cols = ", ".join(f"{k} {v}" for k, v in _COLUMNS.items())
        self._db.execute(f"CREATE TABLE IF NOT EXISTS recordings ({cols})")
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        # 不叫 link_requests：旧库里已有一张同名、结构不同的表
        # 链接提交的请求编号：Beer 没收到回执时按编号核对。删录音时不删这里的记录
        self._db.execute("CREATE TABLE IF NOT EXISTS link_submissions (request_id TEXT PRIMARY KEY, url TEXT NOT NULL,"
                         " prefer TEXT NOT NULL, recording_id TEXT NOT NULL, created_at TEXT NOT NULL)")
        init_cleanup(self._db)
        self._migrate()

    def reserve_cleanup(self, node, job_id, status):
        with self._lock:
            return record_cleanup(self._db, node, job_id, status)

    def confirm_cleanup(self, event_id):
        with self._lock:
            self._db.execute("""UPDATE home_node_cleanup SET status='deleted', policy='confirmed'
                WHERE event_id=? AND status='unconfirmed'""", (event_id,))

    def _migrate(self) -> None:
        """老库补新列（summary_type / mail_error、BeeBox 字段），不丢已有录音。"""
        existing = {row["name"] for row in self._db.execute("PRAGMA table_info(recordings)")}
        for name, decl in _COLUMNS.items():
            if name not in existing:
                self._db.execute(f"ALTER TABLE recordings ADD COLUMN {name} {decl}")

        # 旧版即使调用 no_summary 也先写 running，断电后不能据此授权外发。
        # 仅原有解析步骤或摘要失败可证明启用了 Brew，在 /retry 重置失败步骤前固定下来。
        self._db.execute(
            "UPDATE recordings SET requires_summary = CASE WHEN json_type(steps, '$.resolve') IS NOT NULL"
            " OR json_extract(steps, '$.summarize') = 'failed' THEN 1 ELSE 0 END"
            " WHERE requires_summary IS NULL"
        )

    def close(self) -> None:
        self._db.close()

    def create(self, rec_id: str, filename: str, original_path: Path | str, source_url: str | None = None,
               prefer: str | None = None, resolve: bool = False) -> dict:
        """resolve=True 时只建「上传」「解析」两步，其余由 add_steps 在解析后补上。"""
        with self._lock:
            self._insert(rec_id, filename, original_path, source_url, prefer, resolve)
        return self.get(rec_id)

    def _insert(self, rec_id: str, filename: str, original_path: Path | str, source_url: str | None,
                prefer: str | None, resolve: bool) -> None:
        """写一行录音；调用方要持有 _lock。"""
        keys = ["upload", "resolve"] if resolve else STEP_KEYS
        steps = {k: "pending" for k in keys} | {"upload": "done"}
        now = _now()
        self._db.execute(
            "INSERT INTO recordings (id, filename, original_path, created_at, updated_at, steps, source_url, prefer,"
            " requires_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rec_id, filename, str(original_path), now, now, json.dumps(steps), source_url, prefer, self._requires_summary),
        )

    def create_link_request(self, request_id: str, rec_id: str, url: str, prefer: str,
                            resolve: bool = False) -> tuple[dict, bool]:
        """在一个事务里记下请求编号并建链接任务，返回（请求记录，是不是这次新建的）。

        编号已经用过时什么都不写，返回原来的请求记录；由主键约束保证并发、多连接下只建一次。
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                created = self._db.execute(
                    "INSERT INTO link_submissions (request_id, url, prefer, recording_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT(request_id) DO NOTHING",
                    (request_id, url, prefer, rec_id, _now()),
                ).rowcount == 1
                if created:
                    self._insert(rec_id, url, "", url, prefer, resolve)
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        return self.get_link_request(request_id), created

    def get_link_request(self, request_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM link_submissions WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO meta (key, value) VALUES (?, ?)"
                             " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def get(self, rec_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM recordings WHERE id = ?", (rec_id,)).fetchone()
        return _decode(row) if row else None

    def all(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM recordings ORDER BY created_at DESC, rowid DESC").fetchall()
        return [_decode(r) for r in rows]

    def update(self, rec_id: str, **fields) -> None:
        if "steps" in fields:
            fields["steps"] = json.dumps(fields["steps"])
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE recordings SET {sets} WHERE id = ?", (*fields.values(), rec_id))

    def finish_recording(self, rec_id: str, statuses: dict[str, str], *, delete: bool):
        """本地删除或入库与两条分支的清理意图同时提交。远端只能在提交后访问。"""
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if delete:
                row = self._db.execute("""DELETE FROM recordings WHERE id=?
                    RETURNING brew_job_id, asr_task_id""", (rec_id,)).fetchone()
            else:
                row = self._db.execute("""UPDATE recordings
                    SET steps=json_set(steps,'$.store','done'), updated_at=? WHERE id=?
                    RETURNING brew_job_id, asr_task_id""", (_now(), rec_id)).fetchone()
            if not row:
                return []
            return [(node, job_id, record_cleanup(self._db, node, job_id, statuses[node]))
                    for node, job_id in (("brew", row["brew_job_id"]), ("beebox", row["asr_task_id"]))
                    if job_id]

    def add_steps(self, rec_id: str, keys: list[str], **fields) -> None:
        """补上还没有的步骤（pending），已有的不动。"""
        steps = self.get(rec_id)["steps"]
        for k in keys:
            steps.setdefault(k, "pending")
        self.update(rec_id, steps=steps, **fields)

    def set_step(self, rec_id: str, step: str, status: str, **fields) -> None:
        steps = self.get(rec_id)["steps"]
        steps[step] = status
        self.update(rec_id, steps=steps, **fields)


def _decode(row: sqlite3.Row) -> dict:
    rec = dict(row)
    steps = json.loads(rec["steps"])
    # 按固定顺序排好（JSON 里的顺序不可靠：后补的步骤排在最后）
    rec["steps"] = {k: steps[k] for k in ALL_STEP_KEYS if k in steps}
    return rec
