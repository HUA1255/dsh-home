"""只经过 HTTPS 管理、目录和业务接口测试，节点只接收合成数据。"""

import pytest

from .test_catalog import CATALOG, admin, approve_voice, beer, change, identities, managed
from .test_managed_transcription import voice


def test_new_declaration_preserves_approved_intersection_only(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        tag = client.get(CATALOG, headers=beer).headers["etag"]
        voice.manifest["revision"] += 1
        voice.manifest["capabilities"].append(dict(voice.capability, id="speech.new", binding="beebox.new.v1"))
        review = change(client, admin, "test", 4)
        assert review["health"] == "healthy" and review["state"] == "approved"
        assert {c["id"]: c["approval"] for c in review["capabilities"]} == {
            "speech.transcribe": "approved", "speech.new": "pending"}
        assert client.get(CATALOG, headers={**beer, "If-None-Match": tag}).status_code == 304
        assert "speech.new" not in client.get(CATALOG, headers=beer).text


def test_change_withdrawal_and_reappearance_require_specific_review(voice, admin, beer):
    from .test_managed_transcription import intent

    with managed() as client:
        approve_voice(client, admin)
        original = intent(client, beer)
        voice.manifest["revision"] += 1
        voice.capability["limits"]["max_upload_bytes"] = 5000
        review = change(client, admin, "test", 4)
        assert review["capabilities"][0]["approval"] == "pending"
        assert client.post("/v1/plans", headers=beer, json=original).status_code == 409
        speech = {"capability": "speech.transcribe"}
        change(client, admin, "accept", 4, status=409, **speech)
        change(client, admin, "accept", 5, **speech)
        [offer] = client.get(CATALOG, headers=beer).json()["operations"]
        assert offer["state"] == "ready" and offer["input"]["max_bytes"] == 5000
        change(client, admin, "withdraw", 6, **speech)
        review = change(client, admin, "test", 7)
        assert review["capabilities"][0]["approval"] == "withdrawn"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        change(client, admin, "accept", 8, **speech)
        assert intent(client, beer)["offer_revision"] != offer["offer_revision"]
        voice.manifest.update(revision=9, capabilities=[])
        assert change(client, admin, "test", 9)["removed"] == ["speech.transcribe"]
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        voice.manifest.update(revision=10, capabilities=[voice.capability])
        assert change(client, admin, "test", 10)["capabilities"][0]["approval"] == "pending"
        voice.manifest.update(revision=11)
        voice.capability["data_use"].append("external_site")
        change(client, admin, "test", 11)
        change(client, admin, "accept", 12, status=409, **speech)


def test_brew_checks_scoped_token_and_never_publishes_unmapped_capabilities(identities, monkeypatch, admin, beer):
    import json
    from pathlib import Path

    import httpx

    _, manifest = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "content-b")
    monkeypatch.setenv("HOME_BREW_BUSINESS_TOKEN", "brew-scoped")
    monkeypatch.setenv("HOME_BREW_TOKEN", "old-privileged")
    scoped = False

    def respond(request):
        assert request.method == "GET" and request.headers["authorization"] == "Bearer brew-scoped"
        match request.url.path:
            case "/v1/health":
                raise AssertionError("Brew health can contact a paid model")
            case "/v1/permissions":
                if not scoped:
                    return httpx.Response(404)
                return httpx.Response(403, json={"stage": "auth", "error_code": "AUTH_FORBIDDEN"})
            case "/v1/capabilities":
                assert scoped
                return httpx.Response(200, json=manifest)
        raise AssertionError(request.url.path)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    with managed() as client:
        change(client, admin, "add", 0, node="brew")
        assert change(client, admin, "test", 1, node="brew")["health"] == "failed"
        scoped = True
        assert change(client, admin, "test", 2, node="brew")["health"] == "healthy"
        change(client, admin, "approve", 3, node="brew", capabilities=["other"], status=409)
        approved = change(client, admin, "approve", 3, node="brew", capabilities=["content.collect"])
        assert [c["ready"] for c in approved["capabilities"]] == [True, True, False]
        assert [c["approval"] for c in approved["capabilities"]] == ["approved", "pending", "pending"]
        change(client, admin, "accept", 4, node="brew", capability="text.summarize")
        change(client, admin, "withdraw", 5, node="brew", capability="text.summarize")
        with identities.transaction(write=False) as db:
            audit = db.execute("""SELECT scope FROM home_connection_audit
                WHERE action IN ('approve','accept','withdraw') ORDER BY event_id""").fetchall()
            for event, cap in zip(audit, [approved["capabilities"][i] for i in (0, 1, 1)], strict=True):
                assert json.loads(event["scope"]) == {"manifest_revision": 12, "capabilities": [
                    {"id": cap["id"], "major": 1, "version": cap["version"]}]}
        manifest["revision"] += 1
        manifest["capabilities"][1]["data_use"].append("external_search")
        review = change(client, admin, "test", 6, node="brew")
        assert [c["approval"] for c in review["capabilities"]] == ["approved", "pending", "pending"]
        assert not review["capabilities"][1]["supported"]
        change(client, admin, "accept", 7, node="brew", capability="text.summarize", status=409)
        for key, value in (("execution", "sync"), ("accepts", ["other"]),
                           ("produces", ["other"]), ("data_use", ["node_local"])):
            manifest["revision"] += 1
            manifest["capabilities"][1]["data_use"] = ["external_text_model"]
            for cap in manifest["capabilities"]:
                cap[key] = value
            review = change(client, admin, "test", review["revision"], node="brew")
            assert not any(c["supported"] for c in review["capabilities"])
            manifest["capabilities"] = json.loads(
                (Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())[1]["capabilities"]
        manifest["revision"] += 1
        manifest["capabilities"][2]["requires"][0]["placement"] = "anywhere"
        review = change(client, admin, "test", review["revision"], node="brew")
        assert [c["supported"] for c in review["capabilities"]] == [True, True, False]
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        manifest["revision"] += 1
        manifest["capabilities"] = [
            {"id": "link.resolve", "major": 1, "binding": "brew.resolve.v1", "execution": "sync",
             "accepts": ["link.url"], "produces": ["link.metadata", "media.direct"],
             "data_use": ["external_site"], "ready": True},
            {"id": "research.essay", "major": 1, "binding": "brew.essay.v1", "execution": "job",
             "accepts": ["essay.prompt", "essay.avoid_titles"], "produces": ["essay.md", "references.json"],
             "data_use": ["external_search", "external_site", "external_text_model"], "ready": False,
             "search": {"accepts": ["search.query"], "produces": ["link.url"], "ready": False}},
        ]
        review = change(client, admin, "test", review["revision"], node="brew")
        assert all(c["supported"] for c in review["capabilities"])
        manifest["revision"] += 1
        manifest["capabilities"][0]["execution"] = "job"
        manifest["capabilities"][1]["search"]["produces"] = ["other"]
        review = change(client, admin, "test", review["revision"], node="brew")
        assert not any(c["supported"] for c in review["capabilities"])
        change(client, admin, "pause", review["revision"], node="brew")
    with managed() as restarted:
        assert restarted.get(CATALOG, headers=beer).json()["operations"] == []


def test_revision_anomalies_freeze_until_admin_resolves(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        voice.capability["ready"] = False
        review = change(client, admin, "test", 4)
        assert review["capabilities"][0]["approval"] == "approved"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        voice.capability["ready"] = True
        voice.capability["limits"]["max_upload_bytes"] = 2468
        assert change(client, admin, "test", 5)["conflict"] == "revision_reused"
        voice.manifest["revision"] += 1
        assert change(client, admin, "test", 6)["conflict"] == "revision_reused"
        change(client, admin, "approve", 7, status=409)
        assert change(client, admin, "resolve", 7)["state"] == "pending"
        change(client, admin, "approve", 8)
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        change(client, admin, "grant", 9, app="beer", target="work")
        voice.manifest["revision"] -= 1
        assert change(client, admin, "test", 10)["conflict"] == "revision_rollback"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"


def test_drain_recovers_original_job_even_after_declaration_withdrawal(voice, admin, beer):
    from .test_managed_transcription import prepare, submit, until

    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
        draining = change(client, admin, "drain", 4)
        assert draining["state"] == "draining" and draining["bound_jobs"] == 1
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        voice.manifest.update(revision=8, capabilities=[])
        change(client, admin, "test", 5)
    voice.status = "succeeded"
    voice.block = None
    with managed() as client:
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert voice.calls.count("/v1/jobs") == voice.calls.count("/v1/files") == 1


def test_restart_reprobes_native_connection_without_client_polling(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        previous = client.get(CATALOG, headers=beer).headers["etag"]
        for _ in range(3):
            assert client.get(CATALOG, headers={**beer, "If-None-Match": previous}).status_code == 304
        assert voice.calls.count(CATALOG) == 1
    voice.manifest.update(revision=8, capabilities=[])
    with managed() as restarted:
        result = restarted.get(CATALOG, headers={**beer, "If-None-Match": previous})
        assert result.status_code == 200 and voice.calls.count(CATALOG) == 2
        assert result.json()["operations"][0]["state"] == "unavailable"


def test_dispatch_discovery_freezes_catalog_without_waiting_for_timer(voice, admin, beer):
    from .test_managed_transcription import prepare, submit, until

    with managed() as client:
        form = prepare(client, admin, beer)
        voice.manifest.update(revision=6)
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda r: r["status"] == "waiting" or "/v1/files" in voice.calls)
        assert "/v1/files" not in voice.calls
        [offer] = client.get(CATALOG, headers=beer).json()["operations"]
        assert offer["state"] == "unavailable"


def test_conflicting_identity_never_sends_another_token_or_replaces_owner(voice, admin, beer, monkeypatch):
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "voice-a")
    monkeypatch.setenv("HOME_BREW_BUSINESS_TOKEN", "brew-scoped")
    with managed() as client:
        approve_voice(client, admin)
        change(client, admin, "add", 0, node="brew")
        conflict = change(client, admin, "test", 1, node="brew")
        assert conflict["health"] == "failed" and conflict["problem"] == "duplicate_instance"
        change(client, admin, "approve", 2, node="brew", status=409)
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "ready"
        assert voice.calls == ["/v1/health", "/v1/models", "/v1/capabilities"]


def test_corrupt_or_privileged_responses_never_enable_static_fallback(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        voice.errors[CATALOG] = 401
        assert change(client, admin, "test", 4)["health"] == "failed"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        voice.manifest.update(revision=8)
        voice.capability["binding"] = "scoped-token"
        bad = change(client, admin, "test", 5)
        assert "scoped-token" not in str(bad) and bad["health"] == "failed"
        voice.capability["binding"] = "beebox.transcription.v1"
        voice.capability["search"] = ["wrong"]
        assert change(client, admin, "test", 6)["health"] == "failed"
        voice.capability.pop("search")
        voice.manifest["capabilities"].append(voice.capability)
        assert change(client, admin, "test", 7)["health"] == "failed"
        voice.manifest["capabilities"].pop()
        voice.capability["major"] = True
        assert change(client, admin, "test", 8)["health"] == "failed"
        voice.capability["major"] = 1
        voice.manifest["instance_id"] = "reinstalled"
        assert change(client, admin, "test", 9)["health"] == "failed"
        assert voice.calls.count("/v1/models") == voice.calls.count("/v1/health") == 7


def test_management_displays_pending_diffs_and_drain_controls(admin, voice):
    with managed() as client:
        html = client.get("/manage").text
        assert all(text in html for text in ("待审", "批准此项", "撤回此项", "开始排空", "核实后重新登记"))
        assert not any(text in html for text in ("innerHTML", "scoped-token", "voice-a"))


def test_registration_must_not_pre_authorize_pending_or_frozen_speech(voice, admin):
    with managed() as client:
        change(client, admin, "add", 0)
        voice.manifest["capabilities"] = []
        change(client, admin, "test", 1)
        approved = change(client, admin, "approve", 2)
        assert not approved["can_grant"]
        change(client, admin, "grant", 3, app="beer", target="work", status=409)
        voice.manifest.update(revision=8, capabilities=[voice.capability])
        change(client, admin, "test", 3)
        change(client, admin, "grant", 4, app="beer", target="work", status=409)
        accepted = change(client, admin, "accept", 4, capability="speech.transcribe")
        assert accepted["can_grant"]
        change(client, admin, "grant", 5, app="beer", target="work")
        voice.manifest.update(revision=7)
        change(client, admin, "test", 6)
        change(client, admin, "grant", 7, app="beer", target="more", status=409)


def test_reading_old_job_detects_withdrawal_without_renewing_health(voice, admin, beer):
    from .test_managed_transcription import prepare, submit, until

    voice.block = "/v1/jobs"
    voice.status = "succeeded"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
        voice.manifest.update(revision=8, capabilities=[])
        voice.block = None
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"


def test_periodic_checks_suspend_immediately_and_recover_after_two_successes(voice, admin, beer, monkeypatch):
    import time

    from home_service import catalog

    monkeypatch.setattr(catalog, "PROBE_SECONDS", .06)
    with managed() as client:
        approve_voice(client, admin)
        voice.admin = True

        def wait_until(test):
            deadline = time.monotonic() + 3
            while not test():
                assert time.monotonic() < deadline
                time.sleep(.01)

        def state():
            return client.get(CATALOG, headers=beer).json()["operations"][0]["state"]

        wait_until(lambda: state() == "unavailable")
        initial = voice.calls.count(CATALOG)
        voice.admin = False
        wait_until(lambda: voice.calls.count(CATALOG) > initial)
        assert state() == "unavailable"
        wait_until(lambda: state() == "ready")
        assert voice.calls.count(CATALOG) >= initial + 2


def test_unsupported_new_major_cannot_be_approved_or_disable_unrelated_operation(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        voice.manifest.update(revision=8)
        voice.manifest["capabilities"].append(dict(voice.capability, id="speech.new", major=2))
        review = change(client, admin, "test", 4)
        assert review["health"] == "healthy"
        assert review["capabilities"][1]["approval"] == "pending"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "ready"
        change(client, admin, "accept", 5, capability="speech.new", status=409)


def test_concurrent_grant_cannot_erase_withdrawal(voice, admin, beer):
    import time
    from concurrent.futures import ThreadPoolExecutor

    with managed() as client, ThreadPoolExecutor(1) as pool:
        approve_voice(client, admin)
        voice.manifest.update(revision=8, capabilities=[])
        voice.block = CATALOG
        probe = pool.submit(change, client, admin, "test", 4, status=409)
        try:
            deadline = time.monotonic() + 3
            while voice.calls.count(CATALOG) != 2:
                assert time.monotonic() < deadline
                time.sleep(.01)
            change(client, admin, "grant", 4, app="beer", target="other")
        finally:
            voice.block = None
        probe.result()
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        voice.manifest.update(revision=9, capabilities=[voice.capability])
        latest = change(client, admin, "test", 6)
        assert latest["capabilities"][0]["approval"] == "pending"
        assert len(latest["grants"]) == 2


@pytest.mark.parametrize("local, deny_old_read", [(False, False), (False, True), (True, False), (True, True)])
def test_switch_default_keeps_old_jobs_read_only_on_draining_instance(
        voice, admin, beer, monkeypatch, local, deny_old_read):
    import httpx
    from .conftest import bearer
    from .test_catalog import ADMIN
    from .test_managed_transcription import prepare, submit, until

    if local:
        voice.authorization = None
        voice.mode_headers = {"X-Node-Access-Mode": "local"}
        monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
        monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "local")
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
        change(client, admin, "drain", 4)
    voice.calls.clear()
    voice.status = "succeeded"
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_BASE_URL", "http://127.0.0.1:31415")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_INSTANCE_ID", "voice-a")
    if local:
        monkeypatch.delenv("HOME_BEEBOX_ACCESS_MODE")
        monkeypatch.setenv("HOME_BEEBOX_DRAIN_ACCESS_MODE", "local")
    else:
        monkeypatch.setenv("HOME_BEEBOX_DRAIN_BUSINESS_TOKEN", "scoped-token")
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BEEBOX_INSTANCE_ID", "voice-b")
    monkeypatch.setenv("HOME_BEEBOX_BUSINESS_TOKEN", "token-b")
    new_calls = []

    async def respond(request):
        if request.url.port == 31415:
            assert request.method == "GET"
            return await voice.respond(request)
        assert request.headers["authorization"] == "Bearer token-b"
        new_calls.append(request.url.path)
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"online": True, "ready": True, "queue": {"paused": False}})
        if request.url.path == "/v1/models":
            return httpx.Response(403, json={"error_code": "AUTH_ADMIN_REQUIRED"})
        assert request.url.path == CATALOG
        return httpx.Response(200, json=voice.manifest | {"instance_id": "voice-b"})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    with managed() as client:
        assert client.get(CATALOG, headers=beer).json()["operations"] == [] and not new_calls
        rows = client.get(ADMIN, headers=bearer(admin)).json()["connections"]
        assert rows[-1]["node"] == "beebox_drain" and rows[-1]["bound_jobs"] == 1
        change(client, admin, "approve", rows[-1]["revision"], node="beebox_drain", status=409)
        change(client, admin, "add", 6)
        change(client, admin, "test", 7)
        change(client, admin, "grant", 8, app="beer", target="work", status=409)
        change(client, admin, "approve", 8)
        change(client, admin, "grant", 9, app="beer", target="work")
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "ready"
    voice.block = None
    if deny_old_read:
        voice.errors["/v1/jobs/job-42"] = 403
    with managed() as restarted:
        if deny_old_read:
            until(restarted, beer, run, lambda r: r["status"] == "waiting")
            rows = restarted.get(ADMIN, headers=bearer(admin)).json()["connections"]
            assert rows[-1]["problem"] == "business_denied"
        else:
            until(restarted, beer, run, lambda r: r["status"] == "succeeded")
            assert "/v1/jobs/job-42/exports/md" in voice.calls
        assert not any(path.startswith("/v1/jobs") for path in new_calls)
        assert restarted.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "ready"


@pytest.mark.parametrize("withdrawn, approved", [(True, True), (False, True), (True, False)])
def test_rotated_admin_probe_keeps_only_withdrawal_evidence(
        voice, admin, identities, beer, monkeypatch, withdrawn, approved):
    import httpx

    from .conftest import bearer
    from .test_catalog import ADMIN

    rotated = []

    async def respond(request):
        response = await voice.respond(request)
        if request.url.path == CATALOG and voice.manifest["revision"] == 8:
            rotated.append(identities.local_admin(rotate=True))
        return response

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    with managed() as client:
        if approved:
            before = approve_voice(client, admin)
        else:
            change(client, admin, "add", 0)
            before = change(client, admin, "test", 1)
        extra = dict(voice.capability, id="speech.new", binding="beebox.new.v1")
        voice.manifest.update(revision=8, capabilities=[] if withdrawn else [voice.capability, extra])
        change(client, admin, "test", before["revision"], status=401)
        [new_admin] = rotated
        row = client.get(ADMIN, headers=bearer(new_admin)).json()["connections"][0]
        if not withdrawn:
            assert row == before
            return
        if not approved:
            change(client, new_admin, "approve", row["revision"], capabilities=["speech.transcribe"], status=409)
            return
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        assert row["removed"] == ["speech.transcribe"]
        with identities.transaction(write=False) as db:
            actor, = db.execute("SELECT actor FROM home_connection_audit ORDER BY event_id DESC LIMIT 1").fetchone()
            assert actor == "system"
        voice.manifest.update(revision=9, capabilities=[voice.capability])
        latest = change(client, new_admin, "test", row["revision"])
        assert latest["capabilities"][0]["approval"] == "pending"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"


def test_resolving_background_conflict_does_not_clear_business_denial(voice, admin, beer):
    from .conftest import bearer
    from .test_catalog import ADMIN
    from .test_managed_transcription import prepare, submit, until

    voice.errors["/v1/files"] = 403
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "waiting")
        assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]["problem"] == "business_denied"

    voice.capability["limits"]["max_upload_bytes"] = 2468
    with managed() as restarted:
        frozen = restarted.get(ADMIN, headers=bearer(admin)).json()["connections"][0]
        assert frozen["conflict"] == "revision_reused"
        resolved = change(restarted, admin, "resolve", frozen["revision"])
        assert resolved["health"] == "failed" and resolved["problem"] == "business_denied"
        change(restarted, admin, "approve", resolved["revision"], status=409)

    with managed() as restarted:
        pending = restarted.get(ADMIN, headers=bearer(admin)).json()["connections"][0]
        assert pending["health"] == "failed" and pending["problem"] == "business_denied"
        checked = change(restarted, admin, "test", pending["revision"])
        assert checked["health"] == "healthy" and "problem" not in checked
        approved = change(restarted, admin, "approve", checked["revision"])
        change(restarted, admin, "grant", approved["revision"], app="beer", target="work")
        assert restarted.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "ready"
        assert voice.calls.count("/v1/files") == 1 and "/v1/jobs" not in voice.calls
