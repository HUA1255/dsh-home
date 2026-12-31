"""在同一临时库上验证旧入口、HTTPS 管理和按设备发现。"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app

from .conftest import AUTH, bearer

CATALOG = "/v1/capabilities"
ADMIN = "/admin/v1/connections"


@pytest.fixture
def identities(tmp_path, monkeypatch):
    path = tmp_path / "home.sqlite3"
    path.touch()
    monkeypatch.setenv("HOME_DB_PATH", str(path))
    for node in ["BEEBOX", "BREW"]:
        for key in ["BASE_URL", "TOKEN"]:
            monkeypatch.delenv(f"HOME_{node}_{key}", raising=False)
    return IdentityStore(path, migrate=True)


@pytest.fixture
def admin(identities):
    return identities.local_admin()


@pytest.fixture
def beer(identities, admin):
    return bearer(identities.approve_device(admin, app="beer", targets=["work"]))


def managed():
    return TestClient(create_managed_app(), base_url="https://testserver")


def test_empty_catalog_is_private_to_authenticated_device(identities, admin, beer):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        response = client.get(CATALOG, headers=beer)
        assert response.status_code == 200
        assert response.json() == {"document": "app.catalog", "protocol": 1, "home_id": identities.home_id,
                                   "refresh_after_seconds": 30, "operations": []}
        tag = response.headers["etag"]
        for match in [tag, f'"different", W/{tag}', "*"]:
            cached = client.get(CATALOG, headers={**beer, "If-None-Match": match})
            assert cached.status_code == 304
            assert not cached.content and cached.headers["etag"] == tag
            assert cached.headers["vary"] == "Authorization"
        isolated = client.get(CATALOG, headers={**other, "If-None-Match": tag})
        assert isolated.status_code == 200 and isolated.headers["etag"] != tag
        for headers, status in [({}, 401), (AUTH, 401), (bearer(admin), 403)]:
            denied = client.get(CATALOG, headers={**headers, "If-None-Match": tag})
            assert denied.status_code == status and "etag" not in denied.headers
        assert client.get(f"http://testserver{CATALOG}", headers=beer).status_code == 403


def change(client, admin, action, revision, *, node="beebox", status=200, **fields):
    response = client.post(f"{ADMIN}/{node}/{action}", headers=bearer(admin),
                           json={"revision": revision, **fields})
    assert response.status_code == status
    return response.json()


def test_registration_accepts_only_configured_slots_from_admin(monkeypatch, admin, beer):
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "http://localhost:1234")
    monkeypatch.setenv("HOME_BEEBOX_TOKEN", "secret-node-token")
    with managed() as client:
        assert client.get(ADMIN, headers=beer).status_code == 403
        assert client.post(ADMIN + "/beebox/add", headers=beer, json={"revision": 0}).status_code == 403
        result = client.get(ADMIN, headers=bearer(admin))
        assert result.status_code == 200
        assert "secret-node-token" not in result.text and "localhost" not in result.text
        assert [(row["node"], row["state"]) for row in result.json()["connections"]] == [
            ("beebox", "available"), ("brew", "unconfigured")]
        change(client, admin, "add", 0, node="brew", status=409)
        change(client, admin, "add", 0, node="custom", status=404)
        denied = change(client, admin, "add", 0, status=400, url="http://somewhere", token="hidden")
        assert "hidden" not in str(denied)
        added = change(client, admin, "add", 0)
        assert (added["revision"], added["state"], added["health"]) == (1, "pending", "unknown")
        change(client, admin, "add", 0, status=409)
        change(client, admin, "approve", 1, status=409)
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
    with managed() as client:
        assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0] == added


@pytest.fixture
def nodes(identities, monkeypatch):
    health = {"online": True, "ready": True, "version": "1.0.0", "queue": {"paused": False}}
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.path, self.headers.get("authorization")))
            if callback := health.pop("on_probe", None):
                callback()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(health).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        for node in ["BEEBOX", "BREW"]:
            monkeypatch.setenv(f"HOME_{node}_BASE_URL", f"http://127.0.0.1:{server.server_port}")
            monkeypatch.setenv(f"HOME_{node}_TOKEN", f"test-{node}")
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield health, calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("node", ["beebox", "brew"])
def test_testing_never_approves_or_resumes_a_connection(node, nodes, admin, beer):
    health, calls = nodes
    with managed() as client:
        change(client, admin, "add", 0, node=node)
        assert not calls
        consent = {"confirm_model_probe": True} if node == "brew" else {}
        if consent:
            change(client, admin, "test", 1, node=node, status=409)
            assert not calls
        health["ready"] = "false"
        assert change(client, admin, "test", 1, node=node, **consent)["health"] == "failed"
        change(client, admin, "approve", 2, node=node, status=409)
        health["ready"] = True
        tested = change(client, admin, "test", 2, node=node, **consent)
        assert tested["state"] == "pending" and tested["health"] == "healthy"
        assert calls == [("/v1/health", f"Bearer test-{node.upper()}")] * 2
        change(client, admin, "approve", 2, node=node, status=409)
        assert change(client, admin, "approve", 3, node=node)["state"] == "approved"
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        assert change(client, admin, "pause", 4, node=node)["state"] == "paused"
        assert change(client, admin, "test", 5, node=node, **consent)["state"] == "paused"
        assert len(calls) == 3


def test_grant_is_scoped_to_app_and_device_targets_and_revocable(nodes, identities, admin, beer):
    other = bearer(identities.approve_device(admin, app="other", targets=["work"]))
    archive = bearer(identities.approve_device(admin, app="beer", targets=["archive"]))
    grant = {"app": "beer", "target": "work"}
    with managed() as client:
        change(client, admin, "add", 0)
        change(client, admin, "test", 1)
        change(client, admin, "grant", 2, status=409, **grant)
        change(client, admin, "approve", 2)
        change(client, admin, "grant", 3, status=400, app="beer", target="*")
        empty = client.get(CATALOG, headers=beer)
        assert change(client, admin, "grant", 3, **grant)["grants"] == [grant]
        visible = client.get(CATALOG, headers={**beer, "If-None-Match": empty.headers["etag"]})
        assert visible.status_code == 200
        [op] = visible.json()["operations"]
        assert op == {"id": "audio.transcribe", "title": "录音转写", "major": 1,
                      "offer_revision": op["offer_revision"], "state": "unavailable", "reason": "template_pending"}
        assert op["offer_revision"] and "127.0.0.1" not in visible.text and "test-BEEBOX" not in visible.text
        tag = {"If-None-Match": visible.headers["etag"]}
        for denied in [other, archive]:
            response = client.get(CATALOG + "?app=beer&target=work", headers={**denied, **tag})
            assert response.status_code == 200 and response.json()["operations"] == []
        change(client, admin, "grant", 4, app="beer", target="archive")
        assert client.get(CATALOG, headers={**beer, **tag}).status_code == 304
        assert client.get(CATALOG, headers=archive).json()["operations"]
        change(client, admin, "pause", 5)
        paused = client.get(CATALOG, headers={**beer, **tag})
        [unavailable] = paused.json()["operations"]
        assert unavailable["reason"] == "paused" and unavailable["offer_revision"] != op["offer_revision"]
        assert client.post("/v1/runs", headers=beer).status_code == 404
        change(client, admin, "approve", 6)
        resumed = client.get(CATALOG, headers={**beer, **tag})
        assert resumed.status_code == 200 and resumed.json()["operations"][0]["reason"] == "template_pending"
        change(client, admin, "revoke", 7, **grant)
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        assert client.get(CATALOG, headers=archive).json()["operations"]
    assert len(nodes[1]) == 1


def approve_voice(client, admin):
    change(client, admin, "add", 0)
    change(client, admin, "test", 1)
    change(client, admin, "approve", 2)
    return change(client, admin, "grant", 3, app="beer", target="work")


def test_health_expires_without_silent_reapproval_or_traffic(nodes, admin, beer, monkeypatch):
    import time

    with managed() as client:
        approved = approve_voice(client, admin)
        tag = client.get(CATALOG, headers=beer).headers["etag"]
        change(client, admin, "test", 4)
        assert client.get(CATALOG, headers={**beer, "If-None-Match": tag}).status_code == 304
        monkeypatch.setattr(time, "time", lambda: approved["tested_at"] + 95)
        response = client.get(CATALOG, headers={**beer, "If-None-Match": tag})
        assert response.status_code == 200 and response.json()["operations"][0]["reason"] == "node_unavailable"
        assert len(nodes[1]) == 2
        paused = change(client, admin, "pause", 5)
        assert paused["health"] == "stale"
        change(client, admin, "approve", 6, status=409)
        nodes[0]["queue"]["paused"] = True
        assert change(client, admin, "test", 6)["health"] == "failed"
        change(client, admin, "approve", 7, status=409)


def test_replacing_secret_invalidates_all_grants_and_old_process(nodes, admin, beer, monkeypatch):
    with managed() as old:
        approve_voice(old, admin)
        tag = old.get(CATALOG, headers=beer).headers["etag"]
        monkeypatch.setenv("HOME_BEEBOX_TOKEN", "new-secret")
        with managed() as client:
            voice = client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]
            assert voice["state"] == "available" and voice["grants"] == []
            refreshed = client.get(CATALOG, headers={**beer, "If-None-Match": tag})
            assert refreshed.status_code == 200 and refreshed.json()["operations"] == []
            change(client, admin, "add", voice["revision"])
            change(old, admin, "test", voice["revision"] + 1, status=409)
            assert len(nodes[1]) == 1


def test_pause_preserves_access_to_historical_tasks_only_on_legacy_service(
        nodes, settings, start, monkeypatch):
    from .conftest import upload

    with start() as old:
        recording = upload(old)
        monkeypatch.setenv("HOME_DB_PATH", str(settings.db_path))
        identities = IdentityStore(settings.db_path)
        admin = identities.local_admin()
        beer = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
        with managed() as client:
            approve_voice(client, admin)
            change(client, admin, "pause", 4)
            assert old.get(f"/recordings/{recording}", headers=AUTH).status_code == 200
            assert client.get(f"/recordings/{recording}", headers=beer).status_code == 404
            for path, headers in [(ADMIN, bearer(admin)), (CATALOG, beer), ("/manage", AUTH)]:
                assert old.get("https://testserver" + path, headers=headers).status_code == 404


def test_admin_page_is_https_only_and_has_no_embedded_data(nodes, admin):
    with managed() as client:
        approve_voice(client, admin)
        assert client.get("http://testserver/manage").status_code == 403
        page = client.get("/manage")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert "script-src 'nonce-" in page.headers["content-security-policy"]
        assert page.headers["referrer-policy"] == "no-referrer"
        assert 'type="password"' in page.text and "/manage/pairings" in page.text
        for secret in [admin, "test-BEEBOX", "127.0.0.1", '"work"', "localStorage", "sessionStorage", "innerHTML"]:
            assert secret not in page.text


def test_concurrent_writes_publish_exactly_one_revision(nodes, admin):
    from concurrent.futures import ThreadPoolExecutor

    with managed() as client:
        approve_voice(client, admin)

        def update(action):
            return client.post(f"{ADMIN}/beebox/{action}", headers=bearer(admin), json={"revision": 4})

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(update, ["test", "pause"]))
        assert sorted(r.status_code for r in replies) == [200, 409]
        [winner] = [r.json() for r in replies if r.status_code == 200]
        assert winner["revision"] == 5
        assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0] == winner


def test_admin_cannot_use_a_credential_as_a_visible_grant_identifier(nodes, admin):
    with managed() as client:
        approve_voice(client, admin)
        for value in ("test-BEEBOX", "test-BREW", admin, "x-" + admin, "test-BREW-extra"):
            rejected = change(client, admin, "grant", 4, app="beer", target=value, status=400)
            assert value not in str(rejected)
            assert value not in client.get(ADMIN, headers=bearer(admin)).text


def test_admin_post_requires_bounded_strict_json(nodes, admin):
    with managed() as client:
        url = ADMIN + "/beebox/add"
        response = client.post(url, headers=bearer(admin), content='{"revision":0}')
        assert response.status_code == 415
        duplicated = list(bearer(admin).items()) + [("content-type", "application/json")] * 2
        assert client.post(url, headers=duplicated, json={"revision": 0}).status_code == 415
        for invalid in ["0", True, None, 0.0]:
            change(client, admin, "add", invalid, status=400)
        response = client.post(url, headers={**bearer(admin), "Content-Type": "application/json"},
                               content=iter([b'{"revision":0}', b" " * 4096]))
        assert response.status_code == 413
        assert change(client, admin, "add", 0)["state"] == "pending"


def test_admin_rotation_during_probe_blocks_the_pending_write(nodes, admin, identities):
    health, calls = nodes
    with managed() as client:
        pending = change(client, admin, "add", 0)
        rotated = []
        health["on_probe"] = lambda: rotated.append(identities.local_admin(rotate=True))
        change(client, admin, "test", 1, status=401)
        assert len(calls) == 1
        assert client.get(ADMIN, headers=bearer(rotated[0])).json()["connections"][0] == pending
        change(client, rotated[0], "approve", 1, status=409)


@pytest.mark.parametrize("state", ["pending", "paused"])
def test_approval_rechecks_health_when_write_lock_arrives(nodes, admin, monkeypatch, state):
    import sqlite3
    import time

    with managed() as client:
        change(client, admin, "add", 0)
        current = change(client, admin, "test", 1)
        if state == "paused":
            change(client, admin, "approve", 2)
            current = change(client, admin, "pause", 3)

        # 入站时测试还有效。模拟等待 SQLite 写锁期间恰好过期。
        now = current["tested_at"] + 89
        monkeypatch.setattr(time, "time", lambda: now)
        connect = sqlite3.connect

        def advance_on_write(sql):
            nonlocal now
            if sql == "BEGIN IMMEDIATE":
                now += 1

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(advance_on_write)
            return db

        monkeypatch.setattr(sqlite3, "connect", traced)
        change(client, admin, "approve", current["revision"], status=409)
        row = client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]
        assert row == current | {"health": "stale"}


@pytest.mark.parametrize("legacy_length", [43, 48])
def test_upgrade_keeps_old_credentials_working_but_out_of_public_fields(nodes, admin, identities, legacy_length):
    import hashlib
    import secrets

    from .test_pairing import DEVICE, LIST, REFRESH, START, approval, approved, decision_path, exchange, start

    def old_token(length):
        return secrets.token_hex(24)[:length]

    def digest(value):
        return hashlib.sha256(value.encode()).digest()

    headers = bearer(admin)
    with managed() as client:
        approve_voice(client, admin)
        old_device = exchange(client, approved(client, headers)).json()
        pending = approved(client, headers)
    # 模拟旧库中已签发的 32 字节 urlsafe 及早期 OAuthLib 凭据，重启后仍可领取和轮换。
    proof = old_token(43)
    session, refresh = old_token(legacy_length), old_token(legacy_length)
    with identities.transaction() as db:
        db.execute("UPDATE home_pairings SET proof_digest=? WHERE pairing_id=?",
                   (digest(proof), pending["pairing_id"]))
        db.execute("UPDATE home_devices SET session_digest=? WHERE device_id=?",
                   (digest(session), old_device["device_id"]))
        db.execute("UPDATE home_installations SET refresh_digest=? WHERE device_id=?",
                   (digest(refresh), old_device["device_id"]))

    with managed() as client:
        applicant = start(client)

        def reject(value):
            embedded = "a-" + value + "-b"
            assert client.post(START, json=DEVICE | {"device": embedded}).status_code == 400
            result = client.post(decision_path(applicant), headers=headers,
                                 json=approval(applicant) | {"targets": [embedded]})
            assert result.status_code == 400
            for app, target in [(embedded, "work"), ("beer", embedded)]:
                denied = change(client, admin, "grant", 4, app=app, target=target, status=400)
                assert value not in str(denied)
            for url in (LIST, ADMIN):
                assert value not in client.get(url, headers=headers).text

        for credential in (proof, session, refresh):
            reject(credential)
        assert client.get(CATALOG, headers=bearer(session)).status_code == 200
        claimed = exchange(client, pending, proof).json()
        renewed = client.post(REFRESH, headers=bearer(refresh)).json()
        for credential in (refresh, applicant["proof"], claimed["session"], renewed["refresh"]):
            reject(credential)
        assert client.get(CATALOG, headers=bearer(renewed["session"])).status_code == 200
        assert client.post(REFRESH, headers=bearer(refresh)).status_code == 401
        assert client.get(CATALOG, headers=bearer(renewed["session"])).status_code == 401


def test_admin_audit_records_only_committed_changes_and_redacts_grant_fields(nodes, admin, identities):
    with managed() as client:
        change(client, admin, "add", 0)
        change(client, admin, "test", 1)
        change(client, admin, "approve", 2)
        grant = {"app": "private-app", "target": "private-target"}
        change(client, admin, "grant", 3, **grant)
        change(client, admin, "pause", 3, status=409)
        change(client, admin, "pause", 4)
        change(client, admin, "revoke", 5, **grant)
        nodes[0]["ready"] = False
        change(client, admin, "test", 6)

    with identities.transaction(write=False) as db:
        events = [dict(r) for r in db.execute(
            "SELECT * FROM home_connection_audit WHERE actor='admin' ORDER BY event_id")]
    assert [(e["node"], e["action"], e["before_revision"], e["after_revision"], e["result"]) for e in events] == [
        ("beebox", "add", 0, 1, "pending"), ("beebox", "test", 1, 2, "healthy"),
        ("beebox", "approve", 2, 3, "approved"), ("beebox", "grant", 3, 4, "granted"),
        ("beebox", "pause", 4, 5, "paused"), ("beebox", "revoke", 5, 6, "revoked"),
        ("beebox", "test", 6, 7, "failed")]
    assert events[3]["grant_digest"] and events[3]["grant_digest"] == events[5]["grant_digest"]
    assert all(e["occurred_at"] > 0 for e in events)
    for private in (admin, *grant.values(), "test-BEEBOX", "127.0.0.1", "http://", "snapshot"):
        assert private not in str(events)


def test_preset_audit_distinguishes_startup_changes_from_unchanged_restarts(nodes, admin, identities, monkeypatch):
    with managed() as client:
        approve_voice(client, admin)
    monkeypatch.setenv("HOME_BEEBOX_TOKEN", "new-example-secret")
    with managed() as client:
        assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]["revision"] == 5
    monkeypatch.delenv("HOME_BEEBOX_BASE_URL")
    for _ in range(2):
        with managed() as client:
            assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]["revision"] == 6
    with identities.transaction(write=False) as db:
        events = [dict(r) for r in db.execute(
            "SELECT * FROM home_connection_audit WHERE actor='startup' AND node='beebox' ORDER BY event_id")]
    assert [(e["action"], e["before_revision"], e["after_revision"], e["result"]) for e in events] == [
        ("preset", None, 0, "available"), ("preset", 4, 5, "available"), ("preset", 5, 6, "unconfigured")]
    for private in ("test-BEEBOX", "new-example-secret", "127.0.0.1", "http://", "fingerprint"):
        assert private not in str(events)


def test_audit_failure_rolls_back_the_admin_change(nodes, identities, admin):
    with managed() as client:
        approved = approve_voice(client, admin)
        with identities.transaction() as db:
            db.execute("""CREATE TRIGGER refuse_audit BEFORE INSERT ON home_connection_audit
                          BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
        with TestClient(create_managed_app(), base_url="https://testserver", raise_server_exceptions=False) as failing:
            result = failing.post(ADMIN + "/beebox/pause", headers=bearer(admin), json={"revision": 4})
            assert result.status_code == 500
        assert client.get(ADMIN, headers=bearer(admin)).json()["connections"][0] == approved


def after_authentication(monkeypatch, callback):
    """只暂停首个请求，保留真实鉴权，期间由另一连接完成授权变更。"""
    authenticate = IdentityStore.authenticate

    def interleave(store, token):
        caller = authenticate(store, token)
        monkeypatch.setattr(IdentityStore, "authenticate", authenticate)
        assert caller is not None
        callback()
        return caller

    monkeypatch.setattr(IdentityStore, "authenticate", interleave)


@pytest.mark.parametrize("conditions", [{}, {"If-None-Match": "*"}])
def test_queued_catalog_cannot_see_grant_published_after_revocation(nodes, beer, admin, monkeypatch, conditions):
    with managed() as client, managed() as writer:
        device = client.get("/v1/identity", headers=beer).json()["device_id"]

        def replace_access():
            assert writer.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin)).status_code == 200
            approve_voice(writer, admin)

        after_authentication(monkeypatch, replace_access)
        response = client.get(CATALOG, headers=beer | conditions)
        assert response.status_code == 401
        assert response.json() == {"code": "UNAUTHORIZED", "retryable": False}
        assert response.headers["cache-control"] == "no-store" and "etag" not in response.headers


@pytest.mark.parametrize("path", [ADMIN, "/admin/v1/pairings"])
def test_queued_admin_overview_rechecks_identity_after_rotation(nodes, identities, admin, monkeypatch, path):
    with managed() as client, managed() as writer:
        def rotate():
            new_admin = identities.local_admin(rotate=True)
            change(writer, new_admin, "add", 0)
            assert writer.post("/v1/pairings", json={"app": "beer", "device": "new"}).status_code == 201

        after_authentication(monkeypatch, rotate)
        response = client.get(path, headers=bearer(admin))
        assert response.status_code == 401
        assert response.json() == {"code": "UNAUTHORIZED", "retryable": False}
        assert response.headers["cache-control"] == "no-store"


def test_rotated_admin_cannot_start_a_queued_brew_model_probe(nodes, admin, identities, monkeypatch):
    _, calls = nodes
    with managed() as client:
        change(client, admin, "add", 0, node="brew")
        after_authentication(monkeypatch, lambda: identities.local_admin(rotate=True))
        change(client, admin, "test", 1, node="brew", confirm_model_probe=True, status=401)
        assert calls == []
