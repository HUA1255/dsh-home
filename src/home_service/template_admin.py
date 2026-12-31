"""管理内置模板的发布状态。变更记录也是发布历史，回退追加一条新记录。"""

import json
import time
from typing import Literal

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from .catalog import Change, _version, invalid_change
from .identity import bearer, is_current_admin
from .inbox_files import Rejected
from .management import Identifier, read_form


class Preview(Change):
    operation: Identifier
    action: Literal["withdraw", "rollback", "publish"]
    version: int


class Apply(Preview):
    preview_digest: str


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS home_template_audit (
        revision INTEGER PRIMARY KEY, occurred_at REAL NOT NULL, actor TEXT NOT NULL,
        operation TEXT NOT NULL, action TEXT NOT NULL, before_version INTEGER, after_version INTEGER,
        impact TEXT NOT NULL, preview_digest TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS home_template_history ON home_template_audit(operation,revision)")


def latest(db, name):
    row = db.execute("""SELECT revision,before_version,after_version FROM home_template_audit
        WHERE operation=? ORDER BY revision DESC LIMIT 1""", (name,)).fetchone()
    if row:
        return dict(zip(("revision", "before_version", "after_version"), row))


def binding(db, operation, module):
    event = latest(db, operation)
    if not event:
        # 兼容已发布的原生 v1 和既有授权摘要。
        return module.VERSION
    if event["after_version"] == module.VERSION:
        return {"version": module.VERSION, "revision": event["revision"]}


def preview(db, form, revision, module):
    if form.revision != revision or form.version != module.VERSION:
        raise Rejected(409, "TEMPLATE_CHANGED")
    event = latest(db, form.operation)
    before = event["after_version"] if event else module.VERSION
    if form.action == "rollback":
        if not event or event["before_version"] not in (None, module.VERSION):
            raise Rejected(409, "NO_ROLLBACK")
        after = event["before_version"]
    else:
        after = module.VERSION if form.action == "publish" else None
    if after == before:
        raise Rejected(409, "NO_CHANGE")
    grants = [r[0] for r in db.execute(
        "SELECT epoch FROM home_operation_grants WHERE operation=? ORDER BY epoch", (form.operation,))]
    plans, runs = db.execute("""SELECT count(*) FILTER(WHERE run_id IS NULL AND expires>?), count(run_id)
        FROM home_inbox_plans WHERE operation=?""", (time.time(), form.operation)).fetchone()
    impact = dict(grants=len(grants), unsubmitted_plans=plans, accepted_runs=runs)
    result = dict(operation=form.operation, revision=revision, action=form.action,
                  before_version=before, after_version=after, impact=impact)
    return {**result, "preview_digest": _version(result, grants)}


def manage(inbox, token, form=None):
    from .operations import BUILTINS

    with inbox.store.transaction(write=isinstance(form, Apply)) as db:
        if not is_current_admin(db, token):
            raise Rejected(401, "UNAUTHORIZED")
        revision = db.execute("SELECT coalesce(max(revision),0) FROM home_template_audit").fetchone()[0]
        if form:
            module = BUILTINS.get(form.operation)
            if not module:
                raise Rejected(400, "UNKNOWN_TEMPLATE")
            result = preview(db, form, revision, module)
            if not isinstance(form, Apply):
                return result
            if form.preview_digest != result["preview_digest"]:
                raise Rejected(409, "TEMPLATE_CHANGED")
            revision += 1
            db.execute("INSERT INTO home_template_audit VALUES (?,?,?,?,?,?,?,?,?)",
                       (revision, time.time(), "admin", form.operation, form.action, result["before_version"],
                        result["after_version"], json.dumps(result["impact"]), form.preview_digest))
        templates = [dict(operation=name, version=module.VERSION, published=binding(db, name, module) is not None)
                     for name, module in BUILTINS.items()]
        events = db.execute("SELECT * FROM home_template_audit ORDER BY revision DESC LIMIT 100")
        audit = [dict(dict(r), impact=json.loads(r["impact"])) for r in events]
        return {"revision": revision, "templates": templates, "audit": audit[::-1]}


def mount(admin, inbox):
    @admin.get("/v1/templates")
    def templates(request: Request):
        return manage(inbox, bearer(request))

    @admin.post("/v1/templates/{action}")
    async def update(request: Request, action: str):
        if action not in ("preview", "apply"):
            raise Rejected(404, "UNKNOWN_ACTION")
        form = await read_form(request, Preview if action == "preview" else Apply, invalid_change)
        if isinstance(form, JSONResponse):
            return form
        return await run_in_threadpool(manage, inbox, bearer(request), form)
