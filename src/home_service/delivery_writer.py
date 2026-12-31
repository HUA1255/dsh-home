"""每个目标一个自动写入方。手动领取和处理节点不参与交接。"""

from typing import Literal

from pydantic import BaseModel

from .identity import current_device
from .inbox import FileId
from .inbox_files import Rejected
from .management import Identifier


class WriterRequest(BaseModel, extra="forbid", strict=True):
    target: Identifier
    action: Literal["acquire", "check", "release"]
    grant_id: FileId


class DeliveryWriters:
    def __init__(self, store):
        self.store = store
        with store.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS home_delivery_writers (
                grant_id TEXT PRIMARY KEY, target TEXT NOT NULL, device_id TEXT NOT NULL,
                active INTEGER NOT NULL CHECK(active IN (0,1)))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS home_delivery_writer_target
                ON home_delivery_writers(target) WHERE active=1""")
            # 未见的编号只能替当前设备退役，不能占用其他设备未来的编号。
            db.execute("""CREATE TABLE IF NOT EXISTS home_delivery_writer_cancellations (
                device_id TEXT NOT NULL, grant_id TEXT NOT NULL, target TEXT NOT NULL,
                PRIMARY KEY(device_id, grant_id))""")

    def update(self, user, form):
        with self.store.transaction(write=form.action != "check") as db:
            if current_device(db, user.session_digest) != user:
                raise Rejected(401, "UNAUTHORIZED")
            if form.target not in user.targets:
                raise Rejected()
            key = (form.grant_id, form.target, user.device_id)
            grant = db.execute("""SELECT active, target, device_id FROM home_delivery_writers
                WHERE grant_id=?""", (form.grant_id,)).fetchone()
            if grant and (grant["device_id"] != user.device_id or grant["target"] != form.target):
                raise Rejected(409, "WRITER_CONFLICT")
            if not grant:
                cancelled = db.execute("""SELECT target FROM home_delivery_writer_cancellations
                    WHERE device_id=? AND grant_id=?""", (user.device_id, form.grant_id)).fetchone()
                if cancelled and (form.action != "release" or cancelled["target"] != form.target):
                    raise Rejected(409, "WRITER_CONFLICT")
            if form.action == "release" and not grant:
                db.execute("""INSERT INTO home_delivery_writer_cancellations (grant_id, target, device_id)
                    VALUES (?, ?, ?) ON CONFLICT DO NOTHING""", key)
            elif form.action == "acquire" and not grant:
                # 撤销把 expires_at 设为 0。没撤销的设备始终占用，不允许其他设备抢占。
                db.execute("""UPDATE home_delivery_writers SET active=0 WHERE target=? AND active=1
                    AND device_id IN (SELECT device_id FROM home_devices WHERE expires_at=0)""",
                    (form.target,))
                inserted = db.execute("""INSERT INTO home_delivery_writers
                    (grant_id, target, device_id, active) VALUES (?, ?, ?, 1)
                    ON CONFLICT DO NOTHING""", key).rowcount
                if not inserted:
                    raise Rejected(409, "WRITER_CONFLICT")
            elif not grant or (not grant["active"] and form.action != "release"):
                raise Rejected(409, "WRITER_CONFLICT")
            elif form.action == "release":
                # 保留退役编号，迟到的 acquire 不得使旧授权复活。
                db.execute("UPDATE home_delivery_writers SET active=0 WHERE grant_id=?", (form.grant_id,))
            return {"target": form.target, "grant_id": form.grant_id,
                    "state": "released" if form.action == "release" else "active"}
