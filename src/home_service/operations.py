"""内置业务操作。已配对设备可用全部操作。运行绑定受理时的节点，型号以派出时为准。"""

import json

from . import article, managed_essay, minutes, mixed, registry, summary, template_admin, video
from .catalog import _version
from .inbox_files import Rejected


BUILTINS = {
    "article.save": article,
    "link.organize": mixed,
    "meeting.minutes": minutes,
    "research.essay": managed_essay,
    "text.summarize": summary,
    "video.transcribe": video,
}
# 材料先走文件上传，其余操作在 JSON 中直接提交输入。
FILE_OPERATIONS = ("meeting.minutes", "text.summarize")


def migrate(db):
    template_admin.migrate(db)
    for module in BUILTINS.values():
        module.migrate(db)
    db.execute("""CREATE TABLE IF NOT EXISTS home_operation_runs (
        run_id TEXT PRIMARY KEY, epoch INTEGER NOT NULL, snapshot TEXT NOT NULL)""")


def binding(db, inbox, name):
    module = BUILTINS[name]
    template = template_admin.binding(db, name, module)
    if template is None:
        return
    catalog = inbox.catalog
    nodes = {}
    # 第一个节点提供本操作的能力和型号，其余节点只需核准并就绪。
    names = getattr(module, "NODES", ("brew", "beebox") if getattr(module, "VOICE", False) else ("brew",))
    for node in names:
        snapshot = catalog.read(db, node)
        if (snapshot["state"] != "approved" or snapshot["health"] != "healthy"
                or not snapshot.get("instance_id")):
            return
        nodes[node] = {"instance": snapshot["instance_id"], "fingerprint": catalog.fingerprints[node],
                       "approved": snapshot["_approval"], "denial": snapshot.get("_denial")}
        if node == names[0]:
            primary = snapshot
        if node == "brew":
            continue
        if manifest := snapshot.get("_manifest"):
            if name == "link.organize" and not any(
                    c["id"] == "speech.transcribe" and "media.direct" in c["accepts"]
                    for c in snapshot["capabilities"]):
                return
            nodes[node]["speech"] = manifest
        else:
            return

    required = set(module.CAPABILITIES)
    allowed = required.union(getattr(module, "OPTIONAL", ()))
    approved = {c["id"]: c for c in primary["capabilities"] if c["id"] in allowed and c["supported"]
                and c["approval"] == "approved" and registry.MODEL_HEADERS.get(c["id"], {}).keys() <= c.keys()}
    caps = {key: cap for key, cap in approved.items() if cap["ready"]}
    if not required <= caps.keys():
        return
    spec = _spec(name, module, template, caps, nodes, primary)
    if spec and hasattr(module, "unavailable"):
        spec["unavailable"] = module.unavailable(caps, spec["offer"])
    return spec


def _spec(name, module, template, caps, nodes, primary):
    if not (offer := module.offer(caps)):
        return
    if name == "meeting.minutes":
        offer["input"]["max_bytes"] = nodes["beebox"]["speech"]["limit"]
    versions = {key: [cap["version"], primary.get("_reviews", {}).get(key)] for key, cap in caps.items()}
    models = {key: {header: caps[key][field] for field, header in registry.MODEL_HEADERS[key].items()}
              for key in caps.keys() & registry.MODEL_HEADERS.keys()}
    digest = _version(name, template, offer, nodes, versions, models)
    return {"template": template, "offer": offer, "offer_digest": digest, "nodes": nodes, "models": models}


def offers(db, inbox, user):
    result = []
    for name in BUILTINS if user.targets else ():
        if not (spec := binding(db, inbox, name)):
            continue
        offer = spec["offer"]
        if spec.get("unavailable"):
            offer = {**offer, "input": {**offer["input"], "unavailable": spec["unavailable"]}}
        targets = sorted(user.targets)
        result.append({**offer, "id": name, "major": 1, "state": "ready", "approval": "per_run",
                       "delivery_targets": targets,
                       "offer_revision": _version(user.device_id, user.app, spec["offer_digest"], targets)})
    return result


def current(db, inbox, row):
    return binding(db, inbox, row["operation"])


def accept(db, inbox, row):
    if not (spec := current(db, inbox, row)):
        raise Rejected()
    db.execute("INSERT INTO home_operation_runs VALUES (?,0,?)", (row["run_id"], json.dumps(spec)))
    return 0


def original(db, row):
    saved = db.execute("SELECT snapshot FROM home_operation_runs WHERE run_id=?", (row["run_id"],)).fetchone()
    if not saved:
        raise registry.Unverified
    return json.loads(saved[0])


def model_headers(db, row, capability):
    headers = original(db, row)["models"].get(capability)
    if not headers:
        raise registry.Unverified
    return headers


def node_slot(db, inbox, row, node):
    source = original(db, row)["nodes"].get(node)
    # 仅已受理的视频按原编号续查，待重试的写操作不能借用排空槽。
    if (node == "beebox" and source and row["state"] == "running" and row["job_id"]
            and source["fingerprint"] != inbox.catalog.fingerprints[node]):
        node = "beebox_drain"
    slot = inbox.catalog.slots.get(node)
    if (not source or not slot or source["instance"] != slot.instance
            or source["fingerprint"] != inbox.catalog.fingerprints[node]
            or inbox.catalog.read(db, node)["state"] not in ("pending", "approved", "paused", "draining")):
        raise registry.NodeUnready
    return slot


def brew_slot(db, inbox, row):
    return node_slot(db, inbox, row, "brew")


def voice_slot(db, inbox, row):
    return node_slot(db, inbox, row, "beebox")


def authorized(db, inbox, row):
    from .transcription import device_allowed

    return bool(current(db, inbox, row)) and device_allowed(db, row)


def adopt(db, inbox, row):
    """派出时改用节点当前的型号和能力。受理后换模型不必重新提交。"""
    if spec := current(db, inbox, row):
        db.execute("UPDATE home_operation_runs SET snapshot=? WHERE run_id=?", (json.dumps(spec), row["run_id"]))
