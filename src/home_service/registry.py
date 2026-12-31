"""原生节点声明。管理审批按单项静态声明绑定，只有已实现的模板可发布。"""

import hashlib
import json
import os
import re


class Unverified(Exception):
    pass


class TemporaryRead(Unverified):
    pass


def check_read(response):
    if response.status_code in (408, 429, 500, 502, 503, 504):
        raise TemporaryRead
    return response


# 与语音节点按扩展名接收的媒体格式一致。节点清单不单列格式。
MEDIA_FORMATS = ("wav", "m4a", "mp3", "flac", "ogg", "webm", "mp4", "mov", "mkv")
DEFAULT_RECORDING_BYTES = 4 * 1024**3


def recording_limit():
    """部署可按磁盘与网络调整。写错时用默认值，不放大为不限。"""
    value = os.getenv("HOME_MAX_RECORDING_BYTES", "").strip()
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,14}", value) else DEFAULT_RECORDING_BYTES


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", value)


def _speech(cap):
    limit = cap.get("limits", {}).get("max_upload_bytes")
    if (cap["binding"] == "beebox.transcription.v1" and cap["execution"] == "job"
            and cap["data_use"] == ["node_local"] and "audio.file" in cap["accepts"]
            and {"transcript.md", "subtitles.srt"}.issubset(cap["produces"])
            and type(limit) is int and limit > 0 and not cap.get("requires")):
        return min(limit, recording_limit())
    return None


# 固定适配器的执行方式、输入、产物和外发范围，顺序不影响匹配。
BREW_BINDINGS = {
    "link.resolve": ("brew.resolve.v1", "sync", {"link.url"}, {"link.metadata", "media.direct"},
                     {"external_site"}),
    "content.collect": ("brew.collect.v1", "job", {"link.url"}, {"article.md", "collection.ref"},
                        {"external_site"}),
    "text.summarize": ("brew.summary.v1", "job", {"transcript.md", "article.md", "ocr.txt"},
                       {"summary.md"}, {"external_text_model"}),
    "image.read": ("brew.read_images.v1", "job", {"collection.ref"}, {"ocr.txt", "image.report"},
                   {"external_vision_model"}),
    "research.essay": ("brew.essay.v1", "job", {"essay.prompt", "essay.avoid_titles"},
                       {"essay.md", "references.json"}, {"external_search", "external_site", "external_text_model"}),
}


def _brew(cap):
    name = cap["id"]
    contract = (cap["binding"], cap["execution"], set(cap["accepts"]), set(cap["produces"]), set(cap["data_use"]))
    if BREW_BINDINGS.get(name) != contract:
        return False
    requires = [{"capability": "content.collect", "placement": "same_instance"}] if name == "image.read" else []
    if cap.get("requires", []) != requires:
        return False
    if name == "research.essay":
        search = cap.get("search", {})
        return (search.get("accepts") == ["search.query"] and search.get("produces") == ["link.url"]
                and (not cap["ready"] or search["ready"]))
    return "search" not in cap


async def inspect_brew(client, instance):
    # Brew f391ad4 在路由匹配前拒绝业务白名单之外的请求。用未定义的只读路径，
    # 不读取任务、凭据，也不试发管理写请求。全权令牌得到 404，不能通过核验。
    denied = check_read(await client.get("/v1/permissions"))
    if denied.status_code != 403:
        raise Unverified
    error = denied.json()
    if error["error_code"] != "AUTH_FORBIDDEN" or error["stage"] != "auth":
        raise Unverified
    # Brew 的 health 会向外部模型发送探针。原生登记只读取配置清单。
    response = check_read(await client.get("/v1/capabilities"))
    if response.status_code != 200:
        raise Unverified
    snapshot = parse(response.json(), "brew", instance)
    for cap in snapshot["capabilities"]:
        for key, header in MODEL_HEADERS.get(cap["id"], {}).items():
            values = response.headers.get_list(header)
            if len(values) == 1:
                cap[key] = values[0]
    filter_destinations(snapshot)
    return snapshot


MODEL_HEADERS = {
    "text.summarize": {"model": "X-Brew-Summary-Model"},
    "image.read": {"model": "X-Brew-Vision-Model"},
    "research.essay": {"model": "X-Brew-Summary-Model", "provider": "X-Brew-Search-Provider"},
}


def safe_destination(key, value):
    if key == "provider":
        return value == "tavily"
    if not isinstance(value, str) or len(value) > 128 or ".." in value or value.count(":") > 1:
        return False
    # 保留 Org/A:3.0_v1、deepseek-v4.1-flash 等型号，拒绝地址、端口和常见凭据前缀。
    name, _, tag = value.partition(":")
    if tag.isdigit() or (":" in value and not tag):
        return False
    for part in name.split("/") + ([tag] if tag else []):
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", part)
                or part.lower().startswith(("sk-", "tvly-", "ghp_", "github_pat_"))
                or part.lower() == "localhost" or part.endswith(".")
                or re.search(r"\.(?:[a-z]{2,}|xn--[a-z0-9-]+)$", part, re.IGNORECASE)
                or re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", part)):
            return False
    return True


def filter_destinations(snapshot):
    # 历史快照和冲突候选也会出现在审核页。仅保留完整、无歧义的一组目的地。
    for source in (snapshot, snapshot.get("candidate", {})):
        for cap in source.get("capabilities", []):
            for item in (cap, cap.get("previous", {})):
                keys = MODEL_HEADERS.get(item.get("id"), {})
                if not all(safe_destination(k, item.get(k)) for k in keys):
                    for k in keys:
                        item.pop(k, None)


def unchanged(old, new):
    # 模型是运行时配置，不属于清单静态修订号。切换型号仍须重新审核。
    return old["version"] == new["version"] and all(
        old.get(k) == new.get(k) for k in MODEL_HEADERS.get(old["id"], {}))


def _names(items):
    return isinstance(items, list) and len(items) <= 64 and all(map(_name, items))


def _details(cap):
    details = {}
    for key in ("accepts", "produces", "data_use", "platforms", "platform_subtitles"):
        if key in cap:
            if not _names(cap[key]):
                raise Unverified
            details[key] = cap[key]
    if "link_readiness" in cap:
        ready = cap["link_readiness"]
        if (not isinstance(ready, dict) or len(ready) > 64 or not all(map(_name, ready))
                or any(not isinstance(v, dict) or type(v.get("asr")) is not bool
                       or type(v.get("subtitles")) is not bool for v in ready.values())):
            raise Unverified
        details["link_readiness"] = {k: {"asr": v["asr"], "subtitles": v["subtitles"]} for k, v in ready.items()}
    if "limits" in cap:
        limits = cap["limits"]
        if any(not _name(k) or type(v) is not int or v <= 0 for k, v in limits.items()):
            raise Unverified
        details["limits"] = limits
    if "requires" in cap:
        requirements = cap["requires"]
        if not isinstance(requirements, list) or any(
            not isinstance(r, dict) or set(r) != {"capability", "placement"}
            or not _name(r["capability"]) or not _name(r["placement"]) for r in requirements
        ):
            raise Unverified
        details["requires"] = requirements
    if "search" in cap:
        search = cap["search"]
        if (not isinstance(search, dict) or set(search) != {"accepts", "produces", "ready"}
                or type(search["ready"]) is not bool or not _names(search["accepts"]) or not _names(search["produces"])):
            raise Unverified
        details["search"] = search
    return details


def parse(body, product, instance):
    if (body["document"] != "node.manifest" or type(body["protocol"]) is not int or body["protocol"] != 1
            or body["product"] != product or body["instance_id"] != instance
            or not _name(body["product_version"]) or type(body["revision"]) is not int or body["revision"] < 1
            or not isinstance(body["capabilities"], list) or len(body["capabilities"]) > 64):
        raise Unverified
    entries = {}
    for cap in body["capabilities"]:
        name = cap["id"]
        if (not _name(name) or name in entries or not _name(cap["binding"]) or type(cap["major"]) is not int
                or cap["major"] < 1 or cap["execution"] not in ("job", "sync") or type(cap["ready"]) is not bool
                or not isinstance(cap.get("limits", {}), dict)):
            raise Unverified
        entry = _details(cap)
        if not all(entry.get(k) for k in ("accepts", "produces", "data_use")):
            raise Unverified
        static = {k: v for k, v in cap.items() if k not in ("ready", "ready_without_diarization", "link_readiness")}
        if "search" in cap:
            static["search"] = {k: v for k, v in cap["search"].items() if k != "ready"}
        entry.update({k: cap[k] for k in ("id", "binding", "major", "execution", "ready")})
        entry.update(version=digest(static), approval="pending", supported=False)
        if cap["major"] == 1 and product == "beebox" and name == "speech.transcribe":
            entry["limit"] = _speech(cap)
            entry["supported"] = bool(entry["limit"])
        elif cap["major"] == 1 and product == "brew":
            entry["supported"] = _brew(cap)
        entries[name] = entry
    if product == "brew" and "image.read" in entries and not entries.get("content.collect", {}).get("supported"):
        entries["image.read"]["supported"] = False
    return {"instance_id": instance, "product_version": body["product_version"],
            "manifest_revision": body["revision"], "capabilities": list(entries.values())}


def exposed_strings(data):
    if isinstance(data, str):
        yield data
    elif isinstance(data, list):
        for item in data:
            yield from exposed_strings(item)
    elif isinstance(data, dict):
        for key, value in data.items():
            if key != "version":
                yield key
                yield from exposed_strings(value)


def speech(snapshot):
    for cap in snapshot["capabilities"]:
        if cap.get("limit") and cap["ready"]:
            return {"version": cap["version"], "limit": cap["limit"]}


def publish(current):
    current.pop("_manifest", None)
    selected = speech(current)
    if selected and any(c["approval"] == "approved" and c["id"] == "speech.transcribe"
                        for c in current["capabilities"]):
        current["_manifest"] = selected


def anomaly(current, snapshot):
    if "manifest_revision" not in current:
        return None
    if snapshot["manifest_revision"] < current["manifest_revision"]:
        return "revision_rollback"
    if snapshot["manifest_revision"] == current["manifest_revision"]:
        def versions(data):
            return data["product_version"], {c["id"]: c["version"] for c in data["capabilities"]}
        if versions(current) != versions(snapshot):
            return "revision_reused"


def loses_capability_or_readiness(current, snapshot):
    latest = {c["id"]: c for c in snapshot["capabilities"]}
    for old in current.get("capabilities", []):
        if not old["supported"]:
            continue
        new = latest.get(old["id"])
        if (not new or not new["supported"] or not unchanged(old, new)
                or (old["ready"] and not new["ready"])):
            return True
    return False


def observe(current, snapshot):
    conflict = current.get("conflict") or anomaly(current, snapshot)
    if conflict:
        current.update(conflict=conflict, candidate=snapshot)
        current.pop("_manifest", None)
        return "failed"
    previous = {c["id"]: c for c in current.get("capabilities", [])}
    for cap in snapshot["capabilities"]:
        old = previous.get(cap["id"])
        if old and cap["supported"] and unchanged(old, cap):
            cap["approval"] = old["approval"]
            if "previous" in old:
                cap["previous"] = old["previous"]
        elif old:
            cap["previous"] = {k: v for k, v in old.items() if k != "previous"}
    names = {c["id"] for c in snapshot["capabilities"]}
    current["removed"] = sorted((set(previous) | set(current.get("removed", []))) - names)[:64]
    current.update(snapshot)
    publish(current)
    return "healthy"


def approve_initial(current, selection):
    compatible = {cap["id"] for cap in current["capabilities"] if cap["supported"]}
    if selection is None:
        # 保留 H06 原生转写的单项批准请求。Brew 未指定范围只批准连接。
        selection = compatible & {"speech.transcribe"}
    if len(set(selection)) != len(selection) or not compatible.issuperset(selection):
        return False
    for cap in current["capabilities"]:
        if cap["id"] in selection:
            cap["approval"] = "approved"
    publish(current)
    return True


def audit_scope(current, name=None):
    selected = [cap for cap in current["capabilities"]
                if (cap["id"] == name if name else cap["approval"] == "approved")]
    return json.dumps({"manifest_revision": current["manifest_revision"],
                       "capabilities": [{k: cap[k] for k in ("id", "major", "version")} for cap in selected]})


def interrupt(snapshot, revision):
    """推进节点代次。旧版按应用保存的代次一并推进，退回旧版仍能识别中断。"""
    snapshot["_epochs"] = dict.fromkeys((*snapshot["_epochs"], "*"), revision)


def review(current, name, action):
    for cap in current.get("capabilities", []):
        if cap["id"] != name:
            continue
        if (action == "accept" and current["state"] == "approved" and current["health"] == "healthy"
                and cap["supported"] and cap["approval"] != "approved"):
            cap["approval"] = "approved"
            cap.pop("previous", None)
        elif action == "withdraw" and cap["approval"] == "approved":
            cap["approval"] = "withdrawn"
        else:
            return False
        publish(current)
        current.setdefault("_reviews", {})[name] = current["revision"] + 1
        if name == "speech.transcribe":
            current["_approval"] = current["revision"] + 1
            interrupt(current, current["_approval"])
        return True
    return False
