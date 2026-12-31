"""内置业务操作。已配对设备可用全部操作，已受理的运行绑定受理时的节点、能力和去向。"""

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
                or not snapshot.get("instance_id") or snapshot.get("conflict")):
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
    if spec and name == "article.save" and "image.read" in approved and "image.read" not in caps:
        # 仅就绪状态变化时，原完整授权仍覆盖纯采集。按当前身份、型号和审批代次重算完整摘要。
        spec["full_digest"] = _spec(name, module, template, approved, nodes, primary)["offer_digest"]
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
    return {"template": template, "offer": offer, "offer_digest": digest, "nodes": nodes, "models": models, "versions": versions}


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
    spec = binding(db, inbox, row["operation"])
    if (spec and row["operation"] == "article.save" and "image.read" not in spec["models"]
            and json.loads(row["payload"])["options"].get("read_images")):
        return
    return spec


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


def invalidate_destination(db, inbox, row, capability):
    """在记录节点拒绝的写事务内，仅将原受理时的该项审批转回待审。"""
    saved = original(db, row)
    headers = saved["models"].get(capability)
    if not headers:
        raise registry.Unverified
    if "versions" not in saved:
        # 早期快照只将审批代次记入摘要。无法证明匹配时不能撤销新审批。
        live = binding(db, inbox, row["operation"])
        if not live or live["offer_digest"] != saved["offer_digest"]:
            return False
        saved = live
    return inbox.catalog.invalidate_destination(db, saved["nodes"]["brew"], capability,
                                                headers, saved["versions"][capability])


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
        raise registry.Unverified
    return slot


def brew_slot(db, inbox, row):
    return node_slot(db, inbox, row, "brew")


def voice_slot(db, inbox, row):
    return node_slot(db, inbox, row, "beebox")


def authorized(db, inbox, row):
    from .transcription import device_allowed

    spec = current(db, inbox, row)
    if not spec or not device_allowed(db, row):
        return False
    # 节点、能力和去向须与受理时相同。只有读图的就绪状态变化时，完整摘要不变。
    saved = original(db, row)
    return bool({saved["offer_digest"], saved.get("full_digest")} - {None}
                & {spec["offer_digest"], spec.get("full_digest")})
