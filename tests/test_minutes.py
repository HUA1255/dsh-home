"""独立 HTTPS 入口、合成材料和两个隔离节点。"""

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from .conftest import bearer
from .test_catalog import ADMIN, CATALOG, admin, approve_voice, beer, change, identities, managed
from .test_inbox import confirm, submit, upload
from .test_managed_transcription import intent, until, voice

OPS = "/admin/v1/operations"
NAME = "meeting.minutes"
MODEL = "X-Brew-Summary-Model"


@pytest.fixture
def brew(voice, monkeypatch):
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "content-b")
    monkeypatch.setenv("HOME_BREW_BUSINESS_TOKEN", "restricted")
    manifest = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())[1]
    node = {"headers": {MODEL: "example/a"}, "writes": [], "reads": [], "manifest": manifest}

    async def respond(request):
        if request.url.port == 31415:
            return await voice.respond(request)
        assert request.headers.get("authorization") == node.get("authorization", "Bearer restricted")
        path = request.url.path
        if node["writes"] and path == node.get("probe"):
            node.setdefault("checks", []).append(time.monotonic())
            if node["responses"]:
                return httpx.Response(node["responses"].pop(0))
        if path == "/v1/permissions":
            return httpx.Response(403, json={"stage": "auth", "error_code": "AUTH_FORBIDDEN"})
        if path == "/v1/capabilities":
            return httpx.Response(200, json=manifest, headers=node["headers"])
        if request.method == "POST":
            node["writes"].append(path)
            assert request.headers[MODEL] == "example/a"
            while node.get("block"):
                await asyncio.sleep(.01)
            if node.get("timeout"):
                raise httpx.ReadTimeout("unknown")
        else:
            node["reads"].append(path)
        job = {"id": "sum-1", "kind": "summary", "status": node.get("state", "succeeded"),
               "retryable": node.get("state") == "failed" and not node.get("error_code"),
               "error_code": node.get("error_code")}
        if path == "/v1/jobs":
            assert json.loads(request.content) == {"kind": "summary", "type": "会议",
                "materials": [{"kind": "transcript", "content": voice.exports["md"][1]}]}
            return httpx.Response(node.get("status", 201), json=job)
        if path == "/v1/jobs/sum-1/retry":
            node["state"] = "succeeded"
            return httpx.Response(200, json=dict(job, status="queued", retryable=False))
        if path == "/v1/jobs/sum-1":
            return httpx.Response(200, json=job)
        if path == "/v1/jobs/sum-1/result":
            return httpx.Response(200, json={"job_id": node.get("source", "sum-1"), "status": "succeeded",
                "kind": "summary", "result": {"type": "会议", "markdown": "# 纪要"}})
        raise AssertionError(path)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return node


def setup_nodes(client, admin, beer):
    approve_voice(client, admin)
    change(client, admin, "add", 0, node="brew")
    change(client, admin, "test", 1, node="brew")
    change(client, admin, "approve", 2, node="brew", capabilities=["text.summarize"])
    return intent(client, beer)


def grant(client, admin):
    view = client.get(OPS, headers=bearer(admin)).json()
    offer = next(op for op in view["operations"] if op["operation"] == NAME)
    body = dict(revision=view["revision"], operation=NAME, app="beer", target="work",
                offer_digest=offer["offer_digest"])
    assert client.post(OPS + "/grant", headers=bearer(admin), json=body).status_code == 200
    return body


def meeting(client, beer):
    return next(op for op in client.get(CATALOG, headers=beer).json()["operations"] if op["id"] == NAME)


def test_admin_reviews_model_and_grants_meeting_independently(brew, admin, beer):
    with managed() as client:
        setup_nodes(client, admin, beer)
        assert client.get(OPS, headers=beer).status_code == 403
        body = grant(client, admin)
        assert client.post(OPS + "/grant", headers=bearer(admin), json=body).status_code == 409
        op = meeting(client, beer)
        assert op["delivery_targets"] == ["work"]
        assert op["required_outputs"] == ["transcript.md", "summary.md"]
        assert op["data_use"] == [{"material": "audio", "destination": "家庭语音服务"},
                                  {"material": "transcript.md", "destination": "OpenCode Go / example/a"}]
        assert "content-b" not in str(op) and "restricted" not in str(op)
        assert not brew["writes"]


def prepare(client, admin, beer):
    form = setup_nodes(client, admin, beer)
    grant(client, admin)
    form.update(operation=NAME, offer_revision=meeting(client, beer)["offer_revision"])
    plan = client.post("/v1/plans", headers=beer, json=form).json()
    assert plan["disclosures"] == meeting(client, beer)["data_use"]
    assert plan["outputs"] == ["transcript.md", "summary.md", "subtitles.srt"]
    assert upload(client, beer, plan).status_code == 403
    assert confirm(client, beer, plan).status_code == 200
    return form, plan


def test_changed_destination_expires_plan_even_after_restoring_model(brew, admin, beer):
    with managed() as client:
        form, plan = prepare(client, admin, beer)
        for rev, model in enumerate(["example/b", "example/a"], start=3):
            brew["headers"][MODEL] = model
            view = change(client, admin, "test", rev, node="brew")
            assert view["capabilities"][1]["approval"] == "pending"
            assert upload(client, beer, plan).status_code == 409
            assert intent(client, beer)["operation"] == "audio.transcribe"
        change(client, admin, "accept", 5, node="brew", capability="text.summarize")
        assert intent(client, beer)["operation"] == "audio.transcribe"
        grant(client, admin)
        assert meeting(client, beer)["offer_revision"] != form["offer_revision"]
        assert upload(client, beer, plan).status_code == 409
        assert not brew["writes"]


@pytest.mark.parametrize("headers", [
    {}, {MODEL: "127.0.0.1:31416"}, {MODEL: "https://host"}, [(MODEL, "a"), (MODEL.lower(), "a")],
    {MODEL: "localhost:17498"}, {MODEL: "example.org.:443/v1"}, {MODEL: "intranet:8080/v1"},
    {MODEL: "sk-example-only"}, {MODEL: "Org/TVLY-example"}, {MODEL: "example.org/api"},
    {MODEL: "example.xn--p1ai/v1"}, {MODEL: "example.XN--P1AI/v1"},
    {MODEL: "0:0:0:0:0:0:0:1"}, {MODEL: "org/model,other"},
])
def test_unknown_model_never_publishes_minutes_and_voice_remains(brew, admin, beer, headers):
    brew["headers"] = headers
    with managed() as client:
        setup_nodes(client, admin, beer)
        view = client.get(ADMIN, headers=bearer(admin)).json()
        node = next(row for row in view["connections"] if row["node"] == "brew")
        assert "model" not in node["capabilities"][1]
        assert not client.get(OPS, headers=bearer(admin)).json()["operations"]
        assert intent(client, beer)["operation"] == "audio.transcribe"


def start(client, admin, beer):
    form, plan = prepare(client, admin, beer)
    file = upload(client, beer, plan).json()
    body = dict(form, plan_id=plan["plan_id"], input=file, request_id="meeting1")
    receipt = submit(client, beer, body)
    assert receipt.status_code == 202, receipt.text
    run = receipt.json()
    assert run["step"] == "transcription"
    assert submit(client, beer, body).json()["run_id"] == run["run_id"]
    return run


def test_minutes_authorization_alone_cannot_dispatch_after_revoke(brew, voice, admin, beer):
    with managed() as client:
        run = start(client, admin, beer)
        change(client, admin, "revoke", 4, app="beer", target="work")
        until(client, beer, run, lambda r: "/v1/jobs" in voice.calls)
        body = dict(operation=NAME, app="beer", target="work", revision=1)
        assert client.post(OPS + "/revoke", headers=bearer(admin), json=body).status_code == 200
        grant(client, admin)
        voice.status = "succeeded"
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["step"] == "summary" and result["reason"] == "approval_required"
        assert not brew["writes"]


def test_summary_retry_publishes_one_complete_delivery_after_restart(brew, voice, admin, beer):
    voice.status = "succeeded"
    brew["state"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        failed = until(client, beer, run, lambda r: r["status"] == "failed")
        assert failed["step"] == "summary" and failed["retryable"]
        assert client.get("/v1/deliveries", headers=beer).json() == {"deliveries": []}
    with managed() as client:
        retry = run["status_url"] + "/retry"
        assert client.post(retry, headers=beer, json={"attempt": failed["attempt"]}).status_code == 202
        assert client.post(retry, headers=beer, json={"attempt": failed["attempt"]}).status_code == 409
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        result = client.get(run["status_url"] + "/result", headers=beer).json()
        assert result["missing"] == [] and result["source"]["kind"] == "audio.file"
        contents = {a["role"]: client.get("/v1/artifacts/" + a["id"] + "/content", headers=beer).text
                    for a in result["artifacts"]}
        assert contents == {"transcript.md": voice.exports["md"][1], "subtitles.srt": voice.exports["srt"][1],
                            "summary.md": "# 纪要"}
        [delivery] = client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        body = {k: delivery[k] for k in ("delivery_id", "target", "manifest_version")}
        ack = "/v1/deliveries/" + body["delivery_id"] + "/ack"
        receipt = client.post(ack, headers=beer, json=body).json()
        assert receipt["receipt_id"] and client.post(ack, headers=beer, json=body).json() == receipt
    assert voice.calls.count("/v1/jobs") == voice.calls.count("/v1/files") == 1
    assert brew["writes"] == ["/v1/jobs", "/v1/jobs/sum-1/retry"]


def test_model_change_pauses_unsent_summary_owner_can_recover_transcript(brew, voice, admin, beer, identities):
    import hashlib

    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    voice.block = "/v1/jobs/job-42/result"
    voice.status = "succeeded"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: voice.block in voice.calls)
        brew["headers"][MODEL] = "example/b"
        voice.block = None
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "approval_required" and result["step"] == "summary"
    with managed() as client:
        path = run["status_url"] + "/transcript"
        assert client.get(path, headers=other).status_code == 403
        response = client.get(path, headers=beer)
        assert response.content == voice.exports["md"][1].encode()
        assert response.headers["x-content-sha256"] == hashlib.sha256(response.content).hexdigest()
        assert int(response.headers["content-length"]) == len(response.content)
        assert client.get(run["status_url"] + "/result", headers=beer).status_code == 403
        assert not brew["writes"]


@pytest.mark.parametrize("fields,reason", [
    ({"timeout": True}, "submission_unknown"),
    ({"status": 412}, "approval_required"),
    ({"source": "wrong-job"}, "node_unverified"),
    ({"state": "failed", "error_code": "DESTINATION_MISMATCH"}, "approval_required"),
])
def test_ambiguous_or_wrong_summary_never_replays_or_publishes(brew, voice, admin, beer, fields, reason):
    brew.update(fields)
    voice.status = "succeeded"
    with managed() as client:
        run = start(client, admin, beer)
        result = until(client, beer, run, lambda r: r["status"] in ("waiting", "failed"))
        assert result["status"] == "waiting" and result["reason"] == reason
    with managed() as client:
        assert client.get(run["status_url"], headers=beer).json() == result
        assert client.post(run["status_url"] + "/retry", headers=beer,
                           json={"attempt": result["attempt"]}).status_code == 409
        assert client.get("/v1/deliveries", headers=beer).json() == {"deliveries": []}
        assert brew["writes"] == ["/v1/jobs"]


def test_known_summary_survives_restart_without_resending_and_lists_missing_subtitles(brew, voice, admin, beer):
    voice.status = "succeeded"
    voice.errors["/v1/jobs/job-42/exports/srt"] = 404
    brew["state"] = "running"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r["step"] == "summary" and r["status"] == "running")
    brew["state"] = "succeeded"
    brew["headers"][MODEL] = "example/b"
    with managed() as client:
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        result = client.get(run["status_url"] + "/result", headers=beer).json()
        assert result["missing"] == ["subtitles.srt"]
        assert {a["role"] for a in result["artifacts"]} == {"transcript.md", "summary.md"}
    assert voice.calls.count("/v1/jobs") == 1 and brew["writes"] == ["/v1/jobs"]


def test_management_shows_reviewed_destinations_and_operation_grants(admin):
    with managed() as client:
        page = client.get("/manage").text
        assert "/admin/v1/operations" in page and "offer_digest" in page and "destination" in page
        assert "尚未开放内容操作" not in page
        runs = client.get("/manage/runs").text
        assert "meeting.minutes" in runs and "summary_failed" in runs and "run.step" in runs


def test_lost_summary_retry_response_stops_without_reissuing(brew, voice, admin, beer):
    voice.status = "succeeded"
    brew["state"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        failed = until(client, beer, run, lambda r: r["status"] == "failed")
        brew["timeout"] = True
        retry = run["status_url"] + "/retry"
        assert client.post(retry, headers=beer, json={"attempt": failed["attempt"]}).status_code == 202
        result = until(client, beer, run, lambda r: r["attempt"] > failed["attempt"]
                       and r["status"] in ("failed", "waiting"))
        assert result["status"] == "waiting" and result["reason"] == "submission_unknown"
        assert client.post(retry, headers=beer, json={"attempt": result["attempt"]}).status_code == 409
    assert brew["writes"] == ["/v1/jobs", "/v1/jobs/sum-1/retry"]


def test_meeting_intermediate_expires_and_validates_content(brew, voice, admin, beer, identities):
    voice.status = "succeeded"
    brew["state"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r["status"] == "failed")
        path = run["status_url"] + "/transcript"
        assert client.get(path, headers=beer).status_code == 200
        with identities.transaction() as db:
            db.execute("UPDATE home_minutes_transcripts SET completed_at=completed_at-604800")
        assert client.get(path, headers=beer).status_code == 410
        with identities.transaction() as db:
            db.execute("UPDATE home_minutes_transcripts SET completed_at=completed_at+604800")
            db.execute("UPDATE home_transcription_outputs SET content=? WHERE role='transcript.md'", (b"damaged",))
        assert client.get(path, headers=beer).status_code == 409


def test_recheck_model_before_first_audio_dispatch(brew, voice, admin, beer):
    with managed() as client:
        form, plan = prepare(client, admin, beer)
        file = upload(client, beer, plan).json()
        brew["headers"][MODEL] = "example/b"
        run = submit(client, beer, dict(form, plan_id=plan["plan_id"], input=file, request_id="before")).json()
        result = until(client, beer, run, lambda r: r["status"] == "waiting" or "/v1/files" in voice.calls)
        assert "/v1/files" not in voice.calls
        assert result["reason"] == "approval_required"


def test_pre_minutes_database_keeps_old_delivery_and_never_summarizes(voice, admin, beer, identities):
    from .test_transcript_delivery import finished

    voice.status = "succeeded"
    with managed() as client:
        run = finished(client, admin, beer)
        path = run["status_url"] + "/result"
        manifest = client.get(path, headers=beer).json()
    # 只在临时库模拟 H10 升级输入，保留旧回执和原尝试号。
    with identities.transaction() as db:
        db.execute("ALTER TABLE home_transcription_attempts DROP COLUMN step")
        db.execute("ALTER TABLE home_inbox_plans DROP COLUMN payload")
        for table in ("home_operation_grants", "home_operation_audit", "home_operation_runs",
                      "home_publications", "home_minutes_transcripts"):
            db.execute(f"DROP TABLE {table}")
    with managed() as client:
        assert client.get(path, headers=beer).json() == manifest
        assert client.get(run["status_url"] + "/transcript", headers=beer).status_code == 403
        assert client.get(run["status_url"], headers=beer).json()["status"] == "succeeded"
    assert voice.calls.count("/v1/jobs") == voice.calls.count("/v1/files") == 1


def test_restricted_local_and_trusted_network_require_no_node_tokens(brew, voice, admin, beer, monkeypatch):
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    monkeypatch.delenv("HOME_BREW_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "local")
    monkeypatch.setenv("HOME_BREW_ACCESS_MODE", "trusted_network")
    monkeypatch.setenv("HOME_BREW_BASE_URL", "https://192.168.1.5")
    voice.authorization = None
    voice.mode_headers = {"X-Node-Access-Mode": "local"}
    voice.status = "succeeded"
    brew["authorization"] = None
    brew["headers"]["X-Node-Access-Mode"] = "trusted_network"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert brew["writes"] == ["/v1/jobs"]


def test_cancel_during_summary_creation_preserves_remote_uncertainty_after_restart(brew, voice, admin, beer):
    voice.status = "succeeded"
    brew["block"] = True
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: bool(brew["writes"]))
        cancel = run["status_url"] + "/cancel"
        result = client.post(cancel, headers=beer).json()
        brew["block"] = False
        assert result["status"] == "waiting" and result["reason"] == "remote_cancel_unavailable"
        assert result["step"] == "summary" and result["cancel_requested_at"]
        time.sleep(.35)  # 让迟到的受理号返回并经过下一次调度
        assert client.get(run["status_url"], headers=beer).json() == result
    with managed() as client:
        assert client.post(cancel, headers=beer).json() == result
        assert client.get("/v1/deliveries", headers=beer).json() == {"deliveries": []}
        assert brew["writes"] == ["/v1/jobs"] and not brew["reads"]


@pytest.mark.parametrize("rejection", [{"status": 412}, {"state": "failed", "error_code": "DESTINATION_MISMATCH"}])
def test_destination_rejection_invalidates_other_plans_even_if_next_probe_sees_old_model(
        brew, voice, admin, beer, rejection):
    voice.status = "succeeded"
    brew.update(rejection)
    with managed() as client:
        form, plan = prepare(client, admin, beer)
        other = client.post("/v1/plans", headers=beer, json=form).json()
        assert confirm(client, beer, other).status_code == 200
        file = upload(client, beer, plan).json()
        run = submit(client, beer, dict(form, plan_id=plan["plan_id"], input=file, request_id="first")).json()
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "approval_required"
        assert [op["id"] for op in client.get(CATALOG, headers=beer).json()["operations"]] == ["audio.transcribe"]
        current = change(client, admin, "test", 4, node="brew")
        assert current["capabilities"][1]["approval"] == "pending"
        change(client, admin, "accept", 5, node="brew", capability="text.summarize")
        grant(client, admin)
        assert meeting(client, beer)["offer_revision"] != form["offer_revision"]
        assert upload(client, beer, other, request_id="second").status_code == 409
        assert brew["writes"] == ["/v1/jobs"]


def test_late_rejection_does_not_revoke_fresh_approval_of_same_model(brew, voice, admin, beer):
    voice.status = "succeeded"
    brew.update(block=True, status=412)
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: bool(brew["writes"]))
        change(client, admin, "withdraw", 3, node="brew", capability="text.summarize")
        change(client, admin, "accept", 4, node="brew", capability="text.summarize")
        grant(client, admin)
        current = meeting(client, beer)
        brew["block"] = False
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "approval_required"
        assert meeting(client, beer) == current
        assert brew["writes"] == ["/v1/jobs"]


@pytest.mark.parametrize("vision,search,vision_ok,essay_ok", [
    (["qwen-vl-max"], ["tavily", "tavily"], True, False),
    (["qwen-vl-max", "qwen-vl-max"], ["tavily"], False, True),
    (["qwen-vl-max"], ["other"], True, False),
    (["intranet:8080/v1"], ["tavily"], False, True),
    (["sk-example-only"], ["tavily"], False, True),
    (["qwen-vl-max"], ["tavily"], True, True),
    ([], [], False, False),
])
def test_each_destination_needs_complete_unique_safe_headers(brew, admin, beer, vision, search, vision_ok, essay_ok):
    brew["headers"] = [(MODEL, "Org/A:3.0_v1")]
    brew["headers"].extend(("X-Brew-Vision-Model", value) for value in vision)
    brew["headers"].extend(("X-Brew-Search-Provider", value) for value in search)
    brew["manifest"]["capabilities"].append({
        "id": "research.essay", "major": 1, "binding": "brew.essay.v1", "execution": "job",
        "accepts": ["essay.prompt", "essay.avoid_titles"], "produces": ["essay.md", "references.json"],
        "data_use": ["external_search", "external_site", "external_text_model"], "ready": True,
        "search": {"accepts": ["search.query"], "produces": ["link.url"], "ready": True},
    })
    with managed() as client:
        setup_nodes(client, admin, beer)
        view = client.get(ADMIN, headers=bearer(admin)).json()
        node = next(row for row in view["connections"] if row["node"] == "brew")
        caps = {c["id"]: c for c in node["capabilities"]}
        assert caps["text.summarize"]["model"] == "Org/A:3.0_v1"
        if not vision_ok:
            assert "model" not in caps["image.read"]
        else:
            assert caps["image.read"]["model"] == "qwen-vl-max"
        essay = caps["research.essay"]
        if not essay_ok:
            assert "provider" not in essay and "model" not in essay
        else:
            assert essay["provider"] == "tavily" and essay["model"] == "Org/A:3.0_v1"


@pytest.mark.parametrize("probe,code", [
    ("/v1/permissions", 408), ("/v1/permissions", 429), ("/v1/permissions", 500),
    ("/v1/capabilities", 502), ("/v1/capabilities", 503), ("/v1/capabilities", 504),
])
def test_known_summary_backs_off_and_verifies_again_before_reading_original_job(
        brew, voice, admin, beer, probe, code):
    voice.status = "succeeded"
    brew.update(probe=probe, responses=[code])
    with managed() as client:
        run = start(client, admin, beer)
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert result["status"] == "succeeded"
        assert brew["checks"][1] - brew["checks"][0] >= 1
        assert brew["writes"] == ["/v1/jobs"]
        assert brew["reads"] == ["/v1/jobs/sum-1", "/v1/jobs/sum-1/result"]
        assert meeting(client, beer)["state"] == "ready"


@pytest.mark.parametrize("probe,code", [("/v1/permissions", 401), ("/v1/capabilities", 403)])
def test_known_summary_stops_on_denial_after_temporary_read(brew, voice, admin, beer, probe, code):
    voice.status = "succeeded"
    brew.update(probe=probe, responses=[503, code])
    with managed() as client:
        run = start(client, admin, beer)
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert result["status"] == "waiting" and result["reason"] == "node_unverified"
        assert len(brew["checks"]) == 2
        assert brew["writes"] == ["/v1/jobs"] and not brew["reads"]


@pytest.mark.parametrize("model", ["intranet:8080/v1", "example.xn--p1ai/v1"])
def test_upgrade_hides_unsafe_cached_models_before_another_probe(brew, admin, beer, identities, model):
    with managed() as client:
        prepare(client, admin, beer)
    # 以旧版本可能持久化的连接为升级输入，同时覆盖当前与上次审核的型号。
    with identities.transaction() as db:
        snapshot = json.loads(db.execute("SELECT snapshot FROM home_connections WHERE node='brew'").fetchone()[0])
        cap = snapshot["capabilities"][1]
        cap.update(model=model, previous=dict(cap, model="sk-example-only"))
        db.execute("UPDATE home_connections SET snapshot=? WHERE node='brew'", (json.dumps(snapshot),))
    with managed() as client:
        for path in (ADMIN, OPS):
            page = client.get(path, headers=bearer(admin)).text
            assert model not in page and "sk-example-only" not in page
        assert intent(client, beer)["operation"] == "audio.transcribe"


def test_recheck_before_retry_stops_at_first_destination_mismatch(brew, voice, admin, beer):
    voice.status = "succeeded"
    brew["state"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        failed = until(client, beer, run, lambda r: r["status"] == "failed")
        brew["error_code"] = "DESTINATION_MISMATCH"
        retry = run["status_url"] + "/retry"
        assert client.post(retry, headers=beer, json={"attempt": failed["attempt"]}).status_code == 202
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "approval_required"
        assert brew["writes"] == ["/v1/jobs"] and len(brew["reads"]) == 2
        assert intent(client, beer)["operation"] == "audio.transcribe"
