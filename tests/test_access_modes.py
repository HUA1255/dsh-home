"""H11 只使用临时库和假节点。"""
import json
from pathlib import Path

import httpx
import pytest

from .conftest import bearer
from .test_catalog import ADMIN, CATALOG, admin, beer, change, identities, managed
from .test_managed_transcription import prepare, submit, until, voice


def test_local_speech_and_trusted_content_are_independent(monkeypatch, voice, admin, beer):
    _, brew = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "local")
    monkeypatch.setenv("HOME_BREW_BASE_URL", "https://192.168.1.5")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "content-b")
    monkeypatch.setenv("HOME_BREW_ACCESS_MODE", "trusted_network")
    monkeypatch.setenv("HOME_BREW_TOKEN", "never-attach-legacy")
    voice.status = "succeeded"
    voice.authorization = None
    voice.mode_headers = {"X-Node-Access-Mode": "local"}

    async def respond(request):
        assert "authorization" not in request.headers
        if request.url.host == "127.0.0.1":
            return await voice.respond(request)
        assert request.url.host == "192.168.1.5"
        if request.url.path == "/v1/permissions":
            return httpx.Response(403, json={"error_code": "AUTH_FORBIDDEN", "stage": "auth"})
        assert request.url.path == CATALOG
        return httpx.Response(200, json=brew, headers={"X-Node-Access-Mode": "trusted_network"})

    def direct_only(**kwargs):
        assert kwargs["trust_env"] is False
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", direct_only)
    with managed() as client:
        change(client, admin, "add", 0, node="brew")
        assert change(client, admin, "test", 1, node="brew")["health"] == "healthy"
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        rows = client.get(ADMIN, headers=bearer(admin)).json()["connections"]
        assert [r["access_mode"] for r in rows] == ["local", "trusted_network"]
        assert "/v1/jobs/job-42/exports/md" in voice.calls


@pytest.mark.parametrize("mode,address,token", [
    ("token", "127.0.0.1", ""), ("", "127.0.0.1", ""), ("local", "[::1]", "conflict"),
    ("local", "localhost", ""), ("local", "127.1", ""), ("local", "192.168.1.1", ""),
    ("trusted_network", "127.0.0.1", ""), ("trusted_network", "router.invalid", ""),
    ("trusted_network", "169.254.169.254", ""), ("trusted_network", "8.8.8.8", ""),
    ("trusted_network", "[::ffff:192.168.1.1]", ""), ("trusted_network", "[fe80::1%25en0]", ""),
    ("token", "192.168.2.3#hidden", "scoped"), ("token", "127.0.0.1:0", "scoped"),
    ("token", "0.0.0.0", "scoped"), ("token", "router.invalid@127.0.0.1", "scoped"),
    ("token", "169.254.169.254", "scoped"), ("token", "0x7f000001", "scoped"),
    ("token", "192.168.1.1\\@elsewhere", "scoped"), ("token", "8.8.8.8", "scoped"),
])
def test_invalid_preset_cannot_fall_back_to_old_token(monkeypatch, voice, admin, mode, address, token):
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "http://" + address)
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", mode)
    monkeypatch.setenv("HOME_BEEBOX_BUSINESS_TOKEN", token)
    monkeypatch.setenv("HOME_BEEBOX_TOKEN", "old-token")
    with managed() as client:
        change(client, admin, "add", 0, status=409)
    assert voice.calls == []


def test_switching_mode_revokes_prior_approval_and_records_mode(monkeypatch, voice, admin, beer, identities):
    with managed() as client:
        pending = prepare(client, admin, beer)
    voice.calls.clear()
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "local")
    voice.authorization = None
    voice.mode_headers = {"X-Node-Access-Mode": "local"}
    with managed() as client:
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        assert not voice.calls
        change(client, admin, "add", 5)
        change(client, admin, "test", 6)
        change(client, admin, "approve", 7)
        change(client, admin, "grant", 8, app="beer", target="work")
        assert submit(client, beer, pending).status_code == 409
        assert "/v1/files" not in voice.calls
    with identities.transaction(write=False) as db:
        rows = db.execute("""SELECT scope FROM home_connection_audit
            WHERE action='preset' AND node='beebox' ORDER BY event_id""")
        assert [json.loads(row[0]) for row in rows] == [{"access_mode": "token"}, {"access_mode": "local"}]


@pytest.mark.parametrize("node,method,path", [
    ("beebox", "DELETE", "/v1/jobs/j"), ("beebox", "POST", "/v1/jobs/j/cancel"),
    ("beebox", "POST", "/v1/resolve"), ("beebox", "GET", "https://else.invalid/v1/capabilities"),
    ("brew", "POST", "/v1/files"), ("brew", "GET", "/v1/jobs/j?token=oops"),
    ("brew", "GET", "/v1/health"), ("brew", "GET", "/v1/models"),
    ("beebox_drain", "POST", "/v1/jobs"), ("beebox_drain", "POST", "/v1/jobs/j/retry"),
])
def test_shared_adapter_rejects_out_of_scope_requests(monkeypatch, node, method, path):
    import asyncio
    from home_service import node_access
    from home_service.catalog import Slot

    calls = []

    def respond(request):
        calls.append(request.url)
        return httpx.Response(200)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))

    async def exercise():
        slot = Slot(node, "http://127.0.0.1", "business", "expected")
        async with node_access.connect(slot) as client:
            with pytest.raises(httpx.RequestError):
                await client.request(method, path)

    asyncio.run(exercise())
    assert not calls


def test_legacy_explicit_modes_require_native_scoped_access_before_business(monkeypatch, tmp_path, voice):
    from fastapi.testclient import TestClient
    from home_service.app import create_app
    from home_service.config import Settings
    from .conftest import AUTH, KEY
    from .test_brew import base_env

    base_env(monkeypatch, tmp_path, HOME_ACCESS_KEY=KEY, HOME_BEEBOX_HEALTH_INTERVAL="0",
             HOME_BEEBOX_BASE_URL="http://127.0.0.1", HOME_BEEBOX_TOKEN="",
             HOME_BEEBOX_ACCESS_MODE="token", HOME_BEEBOX_BUSINESS_TOKEN="scoped-token",
             HOME_BREW_BASE_URL="https://192.168.1.5", HOME_BREW_ACCESS_MODE="trusted_network",
             HOME_BREW_INSTANCE_ID="content-b")
    _, brew = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())
    voice.mode_headers = {"X-Node-Access-Mode": "token"}
    content_headers = {"X-Node-Access-Mode": "trusted_network"}
    observed = []

    def content(request):
        assert "authorization" not in request.headers
        observed.append(request.url.path)
        if request.url.path == "/v1/permissions":
            return httpx.Response(403, json={"error_code": "AUTH_FORBIDDEN", "stage": "auth"})
        if request.url.path == CATALOG:
            return httpx.Response(200, json=brew, headers=content_headers)
        assert request.url.path == "/v1/health"
        return httpx.Response(200, json={"online": True, "ready": True})

    app = create_app(Settings.from_env(), beebox_transport=httpx.MockTransport(voice.respond),
                     brew_transport=httpx.MockTransport(content))
    with TestClient(app) as client:
        voice.admin = True
        machines = client.get("/health", headers=AUTH).json()["machines"]
        assert not machines["windows"]["online"] and machines["brew"]["online"]
        assert voice.calls == ["/v1/models"]
        assert observed == ["/v1/permissions", CATALOG, "/v1/health"]
        voice.admin = False
        brew["instance_id"] = "another"
        machines = client.get("/health", headers=AUTH).json()["machines"]
        assert machines["windows"]["online"] and not machines["brew"]["online"]
        assert observed.count("/v1/health") == 1
        voice.calls.clear()
        observed.clear()
        brew["instance_id"] = "content-b"
        voice.mode_headers.clear()
        content_headers["X-Node-Access-Mode"] = "local"
        machines = client.get("/health", headers=AUTH).json()["machines"]
        assert not machines["windows"]["online"] and not machines["brew"]["online"]
        assert voice.calls == ["/v1/models", CATALOG]
        assert observed == ["/v1/permissions", CATALOG]
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BEEBOX_TOKEN", "legacy-admin")
    with pytest.raises((RuntimeError, ValueError)):
        Settings.from_env()


def test_legacy_confirmation_and_deletion_retain_cleanup_obligations(settings, fake_beebox, start):
    import sqlite3
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from home_service.app import create_app
    from .conftest import AUTH, settled, upload, wait_for

    with start() as client:
        rec_id = upload(client)
        wait_for(client, rec_id, settled)
        [job_id] = fake_beebox.jobs
    calls = []

    def respond(request):
        calls.append(request.url)
        return httpx.Response(204)

    local = replace(settings, beebox_base_url="http://[::1]", beebox_token="",
                    beebox_access_mode="local", beebox_instance_id="voice-a")
    with TestClient(create_app(local, beebox_transport=httpx.MockTransport(respond))) as client:
        assert client.post(f"/recordings/{rec_id}/stored", headers=AUTH).json()["status"] == "stored"
        assert client.delete(f"/recordings/{rec_id}", headers=AUTH).status_code == 204
    assert not calls
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT DISTINCT node,job_id,status,policy FROM home_node_cleanup").fetchall() == [
            ("beebox", job_id, "not_authorized", "node_retention")]


@pytest.mark.parametrize("status", [403, 307, 200, 503])
def test_compatibility_delete_requires_confirmation(settings, fake_beebox, start, status):
    import sqlite3
    from .conftest import AUTH, settled, upload, wait_for

    with start() as client:
        rec_id = upload(client)
        wait_for(client, rec_id, settled)
        [job_id] = fake_beebox.jobs

    def deny(request):
        assert request.method == "DELETE" and request.url.host == "windows-beebox"
        return httpx.Response(status, headers={"Location": "https://else.invalid"}, json={})

    with start(httpx.MockTransport(deny)) as client:
        assert client.delete(f"/recordings/{rec_id}", headers=AUTH).status_code == 204
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT node,job_id,status,policy FROM home_node_cleanup").fetchall() == [
            ("beebox", job_id, "unconfirmed", "node_retention")]


def test_explicit_legacy_token_cannot_use_home_admin_or_device(settings, admin, beer):
    from dataclasses import replace
    from home_service.app import create_app

    for token in (admin, beer["Authorization"].split()[1]):
        selected = replace(settings, beebox_access_mode="token", beebox_token=token,
                           beebox_instance_id="voice-a", beebox_base_url="http://127.0.0.1")
        with pytest.raises(RuntimeError, match="业务凭据"):
            create_app(selected)


def test_compatibility_cleanup_cannot_normalize_job_id_into_another_job():
    import asyncio
    from home_service.brew import BrewClient, BrewError

    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(204)

    async def exercise():
        client = BrewClient("http://127.0.0.1", "compat", transport=httpx.MockTransport(respond))
        try:
            with pytest.raises(BrewError):
                await client.delete_job("invalid/../another")
        finally:
            await client.aclose()

    asyncio.run(exercise())
    assert not calls


def test_read_only_legacy_preset_is_not_a_template_connection():
    from home_service import node_access
    from home_service.catalog import Slot

    with pytest.raises(ValueError):
        node_access.connect(Slot("beebox", "http://127.0.0.1", "old"))


def test_brew_explicit_essay_retains_node_task_without_delete(monkeypatch, tmp_path):
    import sqlite3
    import time
    from fastapi.testclient import TestClient
    from home_service.app import create_app
    from home_service.config import Settings
    from .conftest import AUTH, KEY
    from .test_brew import base_env

    base_env(monkeypatch, tmp_path, HOME_ACCESS_KEY=KEY, HOME_BEEBOX_BASE_URL="", HOME_BEEBOX_TOKEN="",
             HOME_BREW_ACCESS_MODE="local", HOME_BREW_INSTANCE_ID="content-b", HOME_BREW_BASE_URL="http://[::1]")
    _, brew = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())
    calls = []

    def content(request):
        assert "authorization" not in request.headers and request.url.host == "::1"
        calls.append(request.method)
        if request.url.path == "/v1/permissions":
            return httpx.Response(403, json={"error_code": "AUTH_FORBIDDEN", "stage": "auth"})
        if request.url.path == CATALOG:
            return httpx.Response(200, json=brew, headers={"X-Node-Access-Mode": "local"})
        if request.url.path == "/v1/jobs":
            return httpx.Response(201, json={"id": "article"})
        if request.url.path == "/v1/jobs/article":
            return httpx.Response(200, json={"status": "succeeded", "id": "article"})
        assert request.url.path == "/v1/jobs/article/result"
        return httpx.Response(200, json={"job_id": "article", "result": {"kind": "essay", "title": "test"}})

    settings = Settings.from_env()
    with TestClient(create_app(settings, brew_transport=httpx.MockTransport(content))) as client:
        article = client.post("/essays", headers=AUTH, json={"prompt": "test"}).json()
        deadline = time.monotonic() + 3
        while client.get("/essays/" + article["id"], headers=AUTH).json()["status"] == "running":
            assert time.monotonic() < deadline
            time.sleep(.01)
        assert client.delete("/essays/" + article["id"], headers=AUTH).status_code == 204
    assert calls.count("POST") == 1 and "DELETE" not in calls
    with sqlite3.connect(settings.db_path) as db:
        assert db.execute("SELECT DISTINCT node,job_id,status,policy FROM home_node_cleanup").fetchall() == [
            ("brew", "article", "not_authorized", "node_retention")]


@pytest.mark.parametrize("status,body", [
    (403, {"error_code": "AUTH_ADMIN_REQUIRED", "stage": "auth"}),
    (401, {"error_code": "AUTH_REQUIRED", "stage": "proxy"}),
    (200, {"items": []}),
    (307, {}),
])
def test_local_permission_probe_requires_the_node_specific_denial(monkeypatch, voice, admin, status, body):
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "local")
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    voice.authorization = None
    voice.mode_headers = {"X-Node-Access-Mode": "local"}
    calls = []

    async def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(status, json=body, headers={"Location": "https://else.invalid/"})
        return await voice.respond(request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    with managed() as client:
        change(client, admin, "add", 0)
        assert change(client, admin, "test", 1)["health"] == "failed"
        assert calls == ["/v1/health", "/v1/models"]
        change(client, admin, "approve", 2, status=409)


@pytest.mark.parametrize("other", [
    "HOME_ACCESS_KEY", "HOME_WEBDAV_PASSWORD", "HOME_NOTIFY_TOKEN", "HOME_BREW_TOKEN",
    "HOME_ASR_TOKEN", "HOME_SMTP_PASSWORD", "HOME_OPENCODE_API_KEY", "HOME_BEEBOX_DRAIN_BUSINESS_TOKEN",
])
def test_managed_token_conflict_is_rejected_before_contact(monkeypatch, voice, admin, other):
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "token")
    monkeypatch.setenv(other, " scoped-token ")
    with managed() as client:
        change(client, admin, "add", 0, status=409)
    assert voice.calls == []


@pytest.mark.parametrize("other", [
    "HOME_BEEBOX_TOKEN", "HOME_BREW_TOKEN", "HOME_BEEBOX_DRAIN_BUSINESS_TOKEN",
    "HOME_ACCESS_KEY", "HOME_WEBDAV_PASSWORD", "HOME_OPENCODE_API_KEY", "HOME_SMTP_PASSWORD",
])
def test_explicit_legacy_rejects_reused_identity_even_with_direct_settings(settings, monkeypatch, other):
    from dataclasses import replace
    from home_service.app import create_app

    monkeypatch.setenv(other, " reused ")
    with pytest.raises(RuntimeError, match="业务凭据"):
        create_app(replace(settings, beebox_access_mode="token", beebox_instance_id="voice-a",
                           beebox_base_url="http://127.0.0.1", beebox_token="reused"))


def test_drain_credential_collision_stops_before_restart_probe(voice, admin, beer, monkeypatch):
    with managed() as client:
        prepare(client, admin, beer)
        change(client, admin, "drain", 4)
    voice.calls.clear()
    monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_BASE_URL", "http://127.0.0.1:31415")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_INSTANCE_ID", "voice-a")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_BUSINESS_TOKEN", "scoped-token")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_ACCESS_MODE", "token")
    monkeypatch.setenv("HOME_ACCESS_KEY", "scoped-token")
    with managed() as client:
        rows = client.get(ADMIN, headers=bearer(admin)).json()["connections"]
        assert "beebox_drain" not in {row["node"] for row in rows}
    assert voice.calls == []


@pytest.mark.parametrize("node", ["beebox", "brew"])
@pytest.mark.parametrize("mode,reported,healthy", [
    ("token", [], False), ("token", ["token", "token"], False),
    ("token", ["Token"], False), ("token", ["token,token"], False),
    ("token", ["trusted_network"], False), ("token", ["token"], True),
    ("local", ["trusted_network"], False), ("local", [], False),
    ("trusted_network", ["local"], False), ("trusted_network", [], False),
    (None, [], True), (None, ["token"], True), (None, ["local"], False),
])
def test_manifest_must_confirm_selected_mode(monkeypatch, identities, admin, node, mode, reported, healthy):
    voice, brew = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())
    manifest = voice if node == "beebox" else brew
    prefix = "HOME_" + node.upper()
    address = "192.168.1.5" if mode == "trusted_network" else "127.0.0.1"
    monkeypatch.setenv(prefix + "_BASE_URL", "https://" + address)
    monkeypatch.setenv(prefix + "_INSTANCE_ID", manifest["instance_id"])
    if mode:
        monkeypatch.setenv(prefix + "_ACCESS_MODE", mode)
    use_token = mode in (None, "token")
    if use_token:
        monkeypatch.setenv(prefix + "_BUSINESS_TOKEN", "limited")
    calls = []

    def respond(request):
        assert request.headers.get("Authorization") == ("Bearer limited" if use_token else None)
        calls.append(request.url.path)
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"online": True, "ready": True, "queue": {"paused": False}})
        if request.url.path == "/v1/models":
            if use_token:
                return httpx.Response(403, json={"error_code": "AUTH_ADMIN_REQUIRED"})
            return httpx.Response(401, json={"error_code": "AUTH_REQUIRED", "stage": "auth"})
        if request.url.path == "/v1/permissions":
            return httpx.Response(403, json={"error_code": "AUTH_FORBIDDEN", "stage": "auth"})
        return httpx.Response(200, json=manifest, headers=[("X-Node-Access-Mode", value) for value in reported])

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    with managed() as client:
        change(client, admin, "add", 0, node=node)
        result = change(client, admin, "test", 1, node=node)
        assert result["health"] == ("healthy" if healthy else "failed")
        if not healthy:
            change(client, admin, "approve", 2, node=node, status=409)
    expected = ["/v1/health", "/v1/models"] if node == "beebox" else ["/v1/permissions"]
    assert calls == [*expected, CATALOG]


def test_mode_changed_after_approval_stops_upload_without_retry(monkeypatch, voice, admin, beer):
    monkeypatch.setenv("HOME_BEEBOX_ACCESS_MODE", "token")
    voice.mode_headers = {"X-Node-Access-Mode": "token"}
    with managed() as client:
        form = prepare(client, admin, beer)
        voice.calls.clear()
        voice.mode_headers["X-Node-Access-Mode"] = "trusted_network"
        run = submit(client, beer, form).json()
        result = until(client, beer, run, lambda r: r["status"] == "waiting" or "/v1/files" in voice.calls)
        assert result["reason"] == "node_unverified"
        assert voice.calls == ["/v1/health", "/v1/models", CATALOG]
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
