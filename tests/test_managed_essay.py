"""研究短文只用独立托管入口、临时数据库和合成节点。"""

import asyncio
import hashlib
import io
import json

import httpx
import pytest
from PIL import Image

from .conftest import bearer, business, revoke, stopped
from .test_catalog import CATALOG, admin, beer, change, identities, managed
from .test_inbox import confirm, submit
from .test_managed_transcription import until, voice
from .test_minutes import MODEL, brew

NAME = "research.essay"
SEARCH = "X-Brew-Search-Provider"


@pytest.fixture
def node(brew):
    brew["headers"][SEARCH] = "tavily"
    brew["manifest"]["capabilities"] = [dict(
        id=NAME, major=1, binding="brew.essay.v1", execution="job", ready=True,
        accepts=["essay.prompt", "essay.avoid_titles"], produces=["essay.md", "references.json"],
        data_use=["external_search", "external_site", "external_text_model"],
        search=dict(accepts=["search.query"], produces=["link.url"], ready=True))]
    return brew


def setup(client, admin):
    change(client, admin, "add", 0, node="brew")
    change(client, admin, "test", 1, node="brew")
    change(client, admin, "approve", 2, node="brew", capabilities=[NAME])


def intent_for(client, beer):
    offer = next(op for op in business(client, beer) if op["id"] == NAME)
    return dict(operation=NAME, major=1, offer_revision=offer["offer_revision"], delivery_target="work",
                input={"prompt": "野花"}, options={"avoid_titles": ["旧标题"]})


def test_search_model_and_public_sites_are_disclosed_before_dispatch(node, admin, beer):
    with managed() as client:
        setup(client, admin)
        intent = intent_for(client, beer)
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        assert plan["outputs"] == ["essay.md", "references.json"]
        assert plan["disclosures"] == [
            {"material": "写作方向、避重标题和检索网页内容", "destination": "OpenCode Go / example/a"},
            {"material": "模型生成的检索词", "destination": "Tavily"},
            {"material": "搜索结果网址", "destination": "搜索结果对应的公开网站"}]
        assert not node["writes"]


@pytest.mark.parametrize("field,invalid", [
    ("input", {"prompt": "a" * 201}), ("input", {"prompt": None}), ("input", {"prompt": "", "url": "x"}),
    ("options", {"avoid_titles": ["旧"] * 101}), ("options", {"avoid_titles": [1]}), ("options", {"script": ""})])
def test_invalid_essay_rejected_before_confirmation(node, admin, beer, field, invalid):
    with managed() as client:
        setup(client, admin)
        intent = intent_for(client, beer)
        intent[field] = invalid
        assert client.post("/v1/plans", headers=beer, json=intent).status_code == 400


@pytest.mark.parametrize("missing", [SEARCH, MODEL, "search"])
def test_search_or_model_missing_no_offer(node, admin, beer, missing):
    if missing == "search":
        cap = node["manifest"]["capabilities"][0]
        cap["search"]["ready"] = cap["ready"] = False
    else:
        node["headers"].pop(missing)
    with managed() as client:
        setup(client, admin)
        assert not business(client, beer)
        assert not node["writes"]


@pytest.fixture
def writer(node, monkeypatch):
    refs = [dict(n=n, title="网页", site="资料站", url=f"https://example.org/{n}", accessed_at="2026-12-30",
                 author=None, published_at=None) for n in (1, 2)]
    node["essay"] = dict(kind="essay", title="新标题", markdown="正文[1][2][1]", references=refs)

    async def respond(request):
        path = request.url.path
        assert request.headers["authorization"] == "Bearer restricted"
        if path == "/v1/permissions":
            return httpx.Response(403, json={"stage": "auth", "error_code": "AUTH_FORBIDDEN"})
        if path == "/v1/capabilities":
            if node.get("probe_outage") and node.get("registered"):
                node["probe_outage"] -= 1
                return httpx.Response(503)
            node["registered"] = True
            return httpx.Response(200, json=node["manifest"], headers=node["headers"])
        if request.method == "POST":
            node["writes"].append((path, json.loads(request.content or b"{}")))
            assert request.headers[MODEL] == node["headers"][MODEL] and request.headers[SEARCH] == "tavily"
            while node.get("blocked"):
                await asyncio.sleep(.01)
            if node.get("timeout"):
                raise httpx.ReadTimeout("lost")
            if node.get("reject"):
                return httpx.Response(412)
            if path.endswith("/retry"):
                node["status"] = "succeeded"
        else:
            assert MODEL not in request.headers and SEARCH not in request.headers
            node["reads"].append(path)
            if "/files/" in path:
                if node.get("image_outage"):
                    node["image_outage"] -= 1
                    return httpx.Response(503)
                content = node["files"].get(path.split("/")[5])
                return httpx.Response(200, content=content) if content is not None else httpx.Response(
                    404, json={"error_code": "FILE_NOT_FOUND"})
            if path == "/v1/jobs/essay1":
                if node.get("switch"):
                    node["manifest"]["instance_id"] = "other"
                while node.get("block_status"):
                    await asyncio.sleep(.01)
            if node.get("transient"):
                node["transient"] -= 1
                return httpx.Response(503)
        job_id = f"essay{len(node['writes'])}" if path == "/v1/jobs" else path.split("/")[3]
        if path.endswith("/result"):
            result = node.get("results", {}).get(job_id, node["essay"])
            return httpx.Response(200, json=dict(job_id=job_id, status="succeeded", kind="essay", result=result))
        return httpx.Response(201 if path == "/v1/jobs" else 200,
                              json=dict(id=job_id, kind="essay", status=node.get("status", "succeeded"),
                                        error_code=node.get("error"), retryable=node.get("status") == "failed"))

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return node


def start(client, admin, beer):
    setup(client, admin)
    intent = intent_for(client, beer)
    plan = client.post("/v1/plans", headers=beer, json=intent).json()
    assert confirm(client, beer, plan).status_code == 200
    body = dict(intent, plan_id=plan["plan_id"], request_id="one")
    response = submit(client, beer, body)
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["step"] == "essay" and run["attempt"] == 1
    assert submit(client, beer, body).json()["run_id"] == run["run_id"]
    return run


def test_replay_publishes_original_citations_once(writer, admin, beer):
    writer["essay"]["references"][0]["url"] = "https://例子.测试:65535/原文"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda x: x["status"] == "succeeded")
    with managed() as client:
        result = client.get(run["status_url"] + "/result", headers=beer).json()
        assert result["source"] == {"kind": "essay.prompt"} and result["missing"] == []
        contents = {a["role"]: client.get("/v1/artifacts/" + a["id"] + "/content", headers=beer).text
                    for a in result["artifacts"]}
        assert contents["essay.md"] == "正文[1][2][1]"
        assert json.loads(contents["references.json"]) == {"title": "新标题", "references": writer["essay"]["references"]}
    assert writer["writes"] == [("/v1/jobs", {"kind": "essay", "prompt": "野花", "avoid_titles": ["旧标题"]})]


def picture(format="PNG"):
    output = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(output, format)
    return output.getvalue()


def illustrate(writer, *contents):
    """配好图片的短文。内容为 None 时节点上没有这个文件。"""
    writer["files"] = {f"f{n}": content for n, content in enumerate(contents, 1)}
    essay = writer["essay"]
    essay["files"] = [dict(id=f"f{n}", filename=f"{n:02d}.png", content_type="image/png", size_bytes=len(content or b"x"),
                           sha256=hashlib.sha256(content or b"x").hexdigest()) for n, content in enumerate(contents, 1)]
    essay["images"] = [dict(file_id=f"f{n}", caption=f"图注{n}", reference=2)
                       for n in range(1, len(contents) + 1)]
    essay["markdown"] = "\n\n".join(["![](image:1)", "正文[1]"] + [
        f"![](image:{n})" for n in range(2, len(contents) + 1)] + ["结尾[2]"])


def delivered(client, beer, run):
    state = until(client, beer, run, lambda x: x["status"] in ("failed", "waiting", "succeeded"))
    assert state["status"] == "succeeded", state
    result = client.get(run["status_url"] + "/result", headers=beer).json()
    assert result["source"] == {"kind": "essay.prompt"} and result["missing"] == []
    return {a["role"]: (a["media_type"], client.get("/v1/artifacts/" + a["id"] + "/content", headers=beer).content)
            for a in result["artifacts"]}


def test_images_are_delivered_in_place_with_captions(writer, admin, beer):
    image = picture()
    illustrate(writer, image, image)
    writer["essay"]["images"][0]["caption"] = "野花[9]*<b>\n第二行"
    writer["image_outage"] = 1
    with managed() as client:
        files = delivered(client, beer, start(client, admin, beer))
    assert files["essay.md"][1].decode() == (
        "![](image-0001.png)\n\n*野花 9 b 第二行 · 来源：资料站*\n\n正文[1]\n\n"
        "![](image-0002.png)\n\n*图注2 · 来源：资料站*\n\n结尾[2]")
    assert files["image-0001.png"] == files["image-0002.png"] == ("image/png", image)
    assert set(json.loads(files["references.json"][1])) == {"title", "references"}


@pytest.mark.parametrize("broken", ["missing", "digest", "not_image", "too_large", "reference", "unsourced", "media", "shape"])
def test_broken_image_is_dropped_and_article_still_delivered(writer, admin, beer, broken):
    illustrate(writer, picture(), picture("JPEG"))
    writer["essay"]["files"][1]["content_type"] = "image/jpeg"
    first, record = writer["essay"]["files"][0], writer["essay"]["images"][0]
    if broken == "missing":
        del writer["files"]["f1"]
    elif broken == "digest":
        first["sha256"] = "0" * 64
    elif broken == "not_image":
        writer["files"]["f1"] = b"<html>"
        first.update(size_bytes=6, sha256=hashlib.sha256(b"<html>").hexdigest())
    elif broken == "too_large":
        first["size_bytes"] = 8 * 1024**2 + 1
    elif broken == "reference":
        record["reference"] = 3
    elif broken == "unsourced":
        record["reference"] = None
    elif broken == "media":
        first["content_type"] = "image/svg+xml"
    else:
        writer["essay"]["images"][0] = "f1"
    with managed() as client:
        files = delivered(client, beer, start(client, admin, beer))
    assert files["essay.md"][1].decode() == "正文[1]\n\n![](image-0001.jpg)\n\n*图注2 · 来源：资料站*\n\n结尾[2]"
    assert set(files) == {"essay.md", "references.json", "image-0001.jpg"}


def test_unmatched_repeated_and_foreign_markers_are_removed(writer, admin, beer):
    illustrate(writer, picture())
    writer["essay"]["markdown"] = ("正文[1]\n\n![](image:1)\n\n![](image:1)\n\n![](image:7)\n\n"
                                   "![](image-0009.png)\n\n结尾[2]")
    with managed() as client:
        files = delivered(client, beer, start(client, admin, beer))
    assert files["essay.md"][1].decode() == "正文[1]\n\n![](image-0001.png)\n\n*图注1 · 来源：资料站*\n\n结尾[2]"


@pytest.mark.parametrize("failure,reason", [("timeout", "submission_unknown"), ("reject", "destination_changed"),
                                            ("queued_switch", "destination_changed")])
def test_refused_or_lost_dispatch_resends_twice_then_can_be_retried(writer, admin, beer, failure, reason):
    if failure == "queued_switch":
        writer.update(status="failed", error="DESTINATION_MISMATCH")
    else:
        writer[failure] = True
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda r: r["status"] == "failed" and r["attempt"] == 3)
        assert state["reason"] == reason and state["retryable"] and business(client, beer)
        assert [path for path, _ in writer["writes"]] == ["/v1/jobs"] * 3
        writer.update(timeout=False, reject=False, status="succeeded", error=None)
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 3}).status_code == 202
        until(client, beer, run, lambda r: r["status"] == "succeeded")


def test_restart_during_dispatch_sends_again(writer, admin, beer):
    writer["blocked"] = True
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: writer["writes"])
    writer["blocked"] = False
    with managed() as client:
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert len(writer["writes"]) == 2


def test_retry_only_original_failed_job_once_after_restart(writer, admin, beer):
    writer["status"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        result = until(client, beer, run, lambda x: x["status"] == "failed")
        assert result["status"] == "failed" and result["retryable"]
    with managed() as client:
        url = run["status_url"] + "/retry"
        assert client.post(url, headers=beer, json={"attempt": 1}).status_code == 202
        assert client.post(url, headers=beer, json={"attempt": 1}).status_code == 409
        assert until(client, beer, run, lambda x: x["status"] == "succeeded")["attempt"] == 2
        assert [path for path, _ in writer["writes"]] == ["/v1/jobs", "/v1/jobs/essay1/retry"]


def test_cancel_during_submission_stops_polling_without_claiming_remote_cancel(writer, admin, beer):
    writer["blocked"] = True
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: writer["writes"])
        cancelled = client.post(run["status_url"] + "/cancel", headers=beer).json()
        writer["blocked"] = False
        assert cancelled["status"] == "cancelled" and cancelled["reason"] == "remote_cancel_unavailable"
    with managed() as client:
        assert client.get(run["status_url"], headers=beer).json() == cancelled
        assert not writer["reads"]


@pytest.mark.parametrize("field,value", [("references", []), ("references", [{}]), ("markdown", "无引用"),
                                         ("title", "旧标题"), ("title", " \ufeff "),
                                         ("references", [{"n": 1, "url": "javascript:run()"}])])
def test_bad_result_cannot_be_delivered(writer, admin, beer, field, value):
    writer["essay"][field] = value
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda x: x["status"] in ("failed", "succeeded"))
        assert state["status"] == "failed"
        assert client.get("/v1/deliveries", headers=beer).json()["deliveries"] == []


@pytest.mark.parametrize("extra", [0, 1])
def test_reference_file_must_fit_beer_utf8_byte_limit(writer, admin, beer, extra):
    essay = writer["essay"]
    refs = essay["references"]
    refs[0]["title"] = ""
    base = json.dumps({"title": essay["title"], "references": refs}, ensure_ascii=False).encode()
    chars, tail = divmod(256 * 1024 + extra - len(base), 3)
    refs[0]["title"] = "图" * chars + "a" * tail
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda x: x["status"] in ("failed", "succeeded"))
        if extra:
            assert state["status"] == "failed" and state["reason"] == "result_invalid"
            assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        else:
            assert state["status"] == "succeeded"
            files = client.get(run["status_url"] + "/result", headers=beer).json()["artifacts"]
            assert next(a["bytes"] for a in files if a["role"] == "references.json") == 256 * 1024


@pytest.mark.parametrize("url", [
    "https://example.org:65536/path", "http://example.org:wrong", "https://127.0.0.256",
    "https://example.org/\x00", "https://example.org/\x7f", "https://example.org/\ufeff",
    "https://@example.org/", "https://%zz/",
])
def test_reference_url_unreadable_by_beer_blocks_publication(writer, admin, beer, url):
    writer["essay"]["references"][0]["url"] = url
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda x: x["status"] in ("failed", "succeeded"))
        assert state["status"] == "failed" and state["reason"] == "result_invalid"
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]


TEMPLATES = "/admin/v1/templates"


def modify(client, admin, revision, action):
    request = dict(operation=NAME, action=action, revision=revision, version=1)
    preview = client.post(TEMPLATES + "/preview", headers=bearer(admin), json=request)
    assert preview.status_code == 200
    data = preview.json()
    assert client.post(TEMPLATES + "/apply", headers=bearer(admin), json=request).status_code != 200
    body = dict(request, preview_digest=data["preview_digest"])
    assert client.post(TEMPLATES + "/apply", headers=bearer(admin), json=body).status_code == 200
    assert client.post(TEMPLATES + "/apply", headers=bearer(admin), json=body).status_code == 409


def test_template_retirement_and_rollback_keep_known_job(writer, admin, beer):
    writer["status"] = "running"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: writer["reads"])
        assert client.get(TEMPLATES, headers=beer).status_code == 403
        modify(client, admin, 0, "withdraw")
        assert not business(client, beer)
    writer["status"] = "succeeded"
    with managed() as client:
        until(client, beer, run, lambda x: x["status"] == "succeeded")
        assert client.get(run["status_url"] + "/result", headers=beer).status_code == 200
        modify(client, admin, 1, "rollback")
        assert business(client, beer)
        view = client.get(TEMPLATES, headers=bearer(admin)).json()
        assert [event["action"] for event in view["audit"]] == ["withdraw", "rollback"]
        assert "野花" not in str(view) and "旧标题" not in str(view)
        assert len(writer["writes"]) == 1


def test_transient_read_rechecks_same_job_only(writer, admin, beer):
    writer["transient"] = 1
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda x: x["status"] in ("waiting", "succeeded"))
        assert state["status"] == "succeeded"
        assert writer["reads"] == ["/v1/jobs/essay1", "/v1/jobs/essay1", "/v1/jobs/essay1/result"]
        assert len(writer["writes"]) == 1


def test_legacy_history_not_resubmitted_and_new_publication_rejects_old_plan(writer, admin, beer, tmp_path):
    from contextlib import closing
    import sqlite3

    with closing(sqlite3.connect(tmp_path / "home.sqlite3", isolation_level=None)) as old:
        old.execute("CREATE TABLE essays(id TEXT PRIMARY KEY, status TEXT, result TEXT)")
        old.execute("INSERT INTO essays VALUES ('first', 'succeeded', ?)", (json.dumps(writer["essay"]),))
        with managed() as client:
            setup(client, admin)
            intent = intent_for(client, beer)
            plan = client.post("/v1/plans", headers=beer, json=intent).json()
            modify(client, admin, 0, "withdraw")
            modify(client, admin, 1, "publish")
            fresh = intent_for(client, beer)
            assert fresh["offer_revision"] != intent["offer_revision"]
            assert confirm(client, beer, plan).status_code == 409
            assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        assert json.loads(old.execute("SELECT result FROM essays").fetchone()[0]) == writer["essay"]
        assert not writer["writes"]


def test_unsupported_template_and_stale_impact_never_apply(node, admin, beer):
    with managed() as client:
        setup(client, admin)
        request = dict(operation=NAME, action="withdraw", revision=0, version=1)
        preview = TEMPLATES + "/preview"
        for invalid in [dict(request, version=2), dict(request, operation="custom"),
                        dict(request, script="x"), dict(request, action="rollback")]:
            assert client.post(preview, headers=bearer(admin), json=invalid).status_code in (400, 409)
        result = client.post(preview, headers=bearer(admin), json=request).json()
        approved = dict(request, preview_digest=result["preview_digest"])
        assert client.post("/v1/plans", headers=beer, json=intent_for(client, beer)).status_code == 200
        assert client.post(TEMPLATES + "/apply", headers=bearer(admin), json=approved).status_code == 409
        assert business(client, beer)


@pytest.mark.parametrize("change_kind", ["search", "provider", "revoke"])
def test_change_between_acceptance_and_dispatch_prevents_disclosure(writer, admin, beer, change_kind):
    # 首个请求阻塞单调度器，在第二个已受理但尚未派发时更改授权。
    writer["blocked"] = True
    with managed() as client:
        first = start(client, admin, beer)
        until(client, beer, first, lambda _: writer["writes"])
        [offer] = business(client, beer)
        intent = dict(operation=NAME, major=1, offer_revision=offer["offer_revision"],
                      delivery_target="work", input={"prompt": ""}, options={})
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        assert confirm(client, beer, plan).status_code == 200
        second = submit(client, beer, dict(intent, plan_id=plan["plan_id"], request_id="second")).json()
        if change_kind == "search":
            cap = writer["manifest"]["capabilities"][0]
            cap["search"]["ready"] = cap["ready"] = False
        elif change_kind == "provider":
            writer["headers"].pop(SEARCH)
        else:
            revoke(client, admin, beer)
        writer["blocked"] = False
        assert stopped(client, admin, second)["reason"] == "node_unverified"
        assert len(writer["writes"]) == 1


def test_model_switched_after_acceptance_is_used_directly(writer, admin, beer):
    writer["blocked"] = True
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: writer["writes"])
        writer["headers"][MODEL] = "example/b"
        writer.update(blocked=False, reject=True)
        until(client, beer, run, lambda r: r["attempt"] > 1)
        writer["reject"] = False
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert business(client, beer)[0]["state"] == "ready"


def test_lost_retry_receipt_reads_the_original_job(writer, admin, beer):
    writer["status"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda x: x["status"] == "failed")
        writer["timeout"] = True
        url = run["status_url"] + "/retry"
        assert client.post(url, headers=beer, json={"attempt": 1}).status_code == 202
        state = until(client, beer, run, lambda x: x["status"] == "failed" and x["attempt"] == 2)
        assert state["reason"] == "essay_failed" and state["retryable"]
    assert [path for path, _ in writer["writes"]] == ["/v1/jobs", "/v1/jobs/essay1/retry"]


def limit_pages(monkeypatch):
    import sqlite3

    connect = sqlite3.connect

    def limited(*args, **kwargs):
        db = connect(*args, **kwargs)
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={pages + 16}")
        return db

    monkeypatch.setattr(sqlite3, "connect", limited)


@pytest.mark.parametrize("sqlite_full", [False, True])
def test_storage_pause_rechecks_same_job_after_restart(writer, admin, beer, monkeypatch, sqlite_full):
    import shutil
    from types import SimpleNamespace

    from home_service import managed_essay

    now = 100
    monkeypatch.setattr(managed_essay, "time", SimpleNamespace(time=lambda: now))
    writer["blocked"] = True
    if sqlite_full:
        writer["essay"]["markdown"] += "a" * 2**20
    with managed() as client, monkeypatch.context() as disk:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: writer["writes"])
        if sqlite_full:
            limit_pages(disk)
        else:
            # 仅够正文，引用清单也要计入。
            disk.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=64 * 1024**2 + 64))
        writer["blocked"] = False
        paused = until(client, beer, run, lambda r: r.get("reason") or r["status"] == "succeeded"
                       or writer["reads"].count("/v1/jobs/essay1/result") > 1)
        assert paused.get("reason") == "insufficient_storage" and paused["status"] == "running"
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
    with managed() as client:
        assert client.get(run["status_url"], headers=beer).json() == paused
        now += 5
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert len(client.get("/v1/deliveries", headers=beer).json()["deliveries"]) == 1
    assert len(writer["writes"]) == 1
    assert writer["reads"] == ["/v1/jobs/essay1", "/v1/jobs/essay1/result"] * 2


@pytest.mark.parametrize("count", [1, 5])
def test_transient_probe_before_dispatch_has_bounded_retries(writer, admin, beer, monkeypatch, count):
    from itertools import count as ticks
    from types import SimpleNamespace

    from home_service import managed_essay

    monkeypatch.setattr(managed_essay, "time", SimpleNamespace(time=ticks(100, 10).__next__))
    writer["probe_outage"] = count
    with managed() as client:
        run = start(client, admin, beer)
        if count == 5:
            failed = until(client, beer, run, lambda r: r["status"] in ("failed", "waiting"))
            assert failed["reason"] == "node_unverified" and not writer["writes"]
            assert client.post(run["status_url"] + "/recheck", headers=beer).status_code == 202
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert not writer["probe_outage"] and len(writer["writes"]) == 1


@pytest.mark.parametrize("reason", ["result_invalid", "node_unverified", "essay_failed"])
def test_cancellation_keeps_first_time_and_cause_after_restart(writer, admin, beer, monkeypatch, reason):
    from itertools import count
    from types import SimpleNamespace

    from home_service import managed_essay

    monkeypatch.setattr(managed_essay, "time", SimpleNamespace(time=count(100, 10).__next__))
    if reason == "result_invalid":
        writer["essay"]["references"] = []
    elif reason == "node_unverified":
        writer["transient"] = 5
    else:
        writer["status"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r.get("reason") == reason)
        path = run["status_url"] + "/cancel"
        cancelled = client.post(path, headers=beer).json()
        assert cancelled["cancel_requested_at"] > 0 and cancelled["previous_reason"] == reason
        assert not cancelled["retryable"]
        assert cancelled["status"] == "cancelled"
        assert (cancelled.get("reason") == "remote_cancel_unavailable") == (reason == "node_unverified")
    with managed() as client:
        assert client.post(path, headers=beer).json() == cancelled
        assert client.get(run["status_url"], headers=beer).json() == cancelled
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 409
        assert len(writer["writes"]) == 1


def test_interrupted_status_retry_does_not_retry_failed_job(writer, admin, beer, monkeypatch):
    from itertools import count
    from types import SimpleNamespace

    from home_service import managed_essay

    monkeypatch.setattr(managed_essay, "time", SimpleNamespace(time=count(100, 10).__next__))
    writer.update(transient=5, status="failed")
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r.get("reason") == "node_unverified")
        assert client.post(run["status_url"] + "/recheck", headers=beer).status_code == 202
        state = until(client, beer, run, lambda r: r["status"] in ("succeeded", "failed"))
        assert state.get("reason") == "essay_failed" and state["attempt"] == 1
        assert len(writer["writes"]) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_result_requires_same_brew_and_active_run(writer, admin, beer, cancel):
    import time

    writer.update(switch=not cancel, block_status=cancel)
    with managed() as client:
        run = start(client, admin, beer)
        if cancel:
            until(client, beer, run, lambda _: writer["reads"])
            assert client.post(run["status_url"] + "/cancel", headers=beer).status_code == 202
            writer["block_status"] = False
            time.sleep(.4)
        state = until(client, beer, run, lambda r: r["status"] in ("waiting", "cancelled", "succeeded"))
        assert writer["reads"] == ["/v1/jobs/essay1"]
        assert state["reason"] == ("remote_cancel_unavailable" if cancel else "node_unverified")
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]


def test_large_essay_sqlite_full_does_not_starve_next_job(writer, admin, beer, monkeypatch):
    from types import SimpleNamespace

    from home_service import managed_essay

    now = 100
    monkeypatch.setattr(managed_essay, "time", SimpleNamespace(time=lambda: now))
    writer["status"] = "running"
    with managed() as client:
        first = start(client, admin, beer)
        [offer] = business(client, beer)
        intent = dict(operation=NAME, major=1, offer_revision=offer["offer_revision"],
                      delivery_target="work", input={"prompt": ""}, options={})
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        assert confirm(client, beer, plan).status_code == 200
        second = submit(client, beer, dict(intent, plan_id=plan["plan_id"], request_id="second")).json()
        until(client, beer, second, lambda _: "/v1/jobs/essay2" in writer["reads"])
    writer["status"] = "succeeded"
    writer["results"] = {"essay1": dict(writer["essay"], markdown="[1][2]" + "a" * 2**20)}
    limit_pages(monkeypatch)
    now += 4
    with managed() as client:
        until(client, beer, second, lambda r: r["status"] == "succeeded")
        assert client.get(first["status_url"], headers=beer).json()["reason"] == "insufficient_storage"
        assert writer["reads"].count("/v1/jobs/essay1/result") == 1
        assert len(writer["writes"]) == 2
