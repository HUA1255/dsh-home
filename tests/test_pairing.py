"""H04：通过独立 HTTPS 接口与资源归属接口验证设备授权。"""

import re
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app

from .conftest import bearer


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "managed.sqlite"
    path.touch()
    monkeypatch.setenv("HOME_DB_PATH", str(path))
    return IdentityStore(path, migrate=True)


@pytest.fixture
def admin(store):
    return bearer(store.local_admin())


@pytest.fixture
def api(store):
    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        yield client


START = "/v1/pairings"
LIST = "/admin/v1/pairings"
REFRESH = "/v1/sessions/refresh"
DEVICE = {"app": "beer", "device": "测试电脑"}


def start(api, **extra):
    response = api.post(START, json=DEVICE | extra)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_only_managed_https_accepts_requests_and_only_admin_sees_them(api, admin, store):
    assert api.post(START, headers=bearer("home-test-key"), json=DEVICE).status_code == 403
    assert api.post("http://testserver" + START, json=DEVICE).status_code == 403
    p = start(api, requested_targets=["work"])
    assert p["home_id"] == store.home_id and p["expires_in_seconds"] == 300
    assert re.fullmatch(r"[0-9]{3}-[0-9]{3}", p["check_code"])
    assert len(p["proof"]) >= 40
    assert api.get(LIST, headers=bearer(p["proof"])).status_code == 401
    with TestClient(create_managed_app(), base_url="https://testserver") as reopened:
        result = reopened.get(LIST, headers=admin)
    assert p["proof"] not in result.text
    request, = result.json()["requests"]
    assert request.items() >= (DEVICE | {"pairing_id": p["pairing_id"], "check_code": p["check_code"],
                                       "source": "testclient", "requested_targets": ["work"],
                                       "state": "pending"}).items()


def test_untrusted_request_is_bounded_and_cannot_assign_privileges(api, admin):
    for extra in [{"app": "../admin"}, {"device": "\u202etest"}, {"device": " "},
                  {"device": "x" * 81}, {"targets": ["work"]}, {"requested_targets": ["*"]},
                  {"role": "admin"}, {"requested_targets": ["a", "a"]}]:
        result = api.post(START, json=DEVICE | extra)
        assert result.status_code == 400
        assert result.json() == {"code": "INVALID_REQUEST", "retryable": False}
    assert api.post(START, headers=admin, json=DEVICE).status_code == 403
    assert api.post(START, content=b"x" * 5000).status_code == 413
    assert api.get(LIST, headers=admin).json()["requests"] == []


def test_concurrent_rate_and_pending_limits_survive_restart(api, admin, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: api.post(START, json=DEVICE), range(8)))
    assert sorted(r.status_code for r in results) == [201] * 5 + [429] * 3
    with TestClient(create_managed_app(), base_url="https://testserver") as other:
        result = other.post(START, json=DEVICE, headers={"X-Forwarded-For": "192.0.2.1"})
        assert result.status_code == 429 and int(result.headers["retry-after"]) > 0
        now += 60
        for _ in range(5):
            start(other)
        now += 60
        assert other.post(START, json=DEVICE).status_code == 429
        now += 180
        start(other)
        assert len(other.get(LIST, headers=admin).json()["requests"]) == 6


def decision_path(p, action="approve"):
    return f"{LIST}/{p['pairing_id']}/{action}"


def approval(p):
    return {"check_code": p["check_code"], "app": "beer", "targets": ["work"]}


def test_admin_must_confirm_app_code_and_targets_and_only_one_decision_wins(api, admin):
    p = start(api)
    grant = approval(p)
    path = decision_path(p)
    for bad in [{"check_code": p["check_code"]}, grant | {"app": "other"},
                grant | {"check_code": "999-999" if p["check_code"] != "999-999" else "111-111"},
                grant | {"targets": ["work", "work"]}, grant | {"targets": ["*"]}]:
        assert api.post(path, headers=admin, json=bad).status_code in (400, 403)
    with ThreadPoolExecutor(2) as pool:
        approve = pool.submit(api.post, path, headers=admin, json=grant)
        deny = pool.submit(api.post, decision_path(p, "deny"), headers=admin)
        first, second = sorted((approve.result(), deny.result()), key=lambda r: r.status_code)
    assert first.status_code == 200 and first.json() in ({"state": "approved"}, {"state": "denied"})
    assert second.status_code == 409


def exchange(api, p, proof=None):
    path = f"{START}/{p['pairing_id']}/exchange"
    return api.post(path, headers=bearer(proof or p["proof"]))


def test_polling_proof_backoff_and_termination(api, admin, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    p = start(api)
    other = start(api)
    assert p["interval_seconds"] == 5
    for bad in (p["check_code"], other["proof"]):
        assert exchange(api, p, bad).status_code == 403
    pending = exchange(api, p)
    assert pending.status_code == 409 and pending.json() == {"code": "PENDING", "retryable": True}
    assert pending.headers["retry-after"] == "5"
    early = exchange(api, p)
    assert early.status_code == 429 and early.headers["retry-after"] == "10"
    now += 10
    assert exchange(api, p).headers["retry-after"] == "10"
    assert api.post(decision_path(p, "deny"), headers=admin).json() == {"state": "denied"}
    denied = exchange(api, p)
    assert denied.status_code == 403 and denied.json() == {"code": "DENIED", "retryable": False}
    late = start(api)
    assert api.post(decision_path(other), json=approval(other), headers=admin).status_code == 200
    now += 300
    assert api.post(decision_path(late), json=approval(late), headers=admin).status_code == 410
    expired = exchange(api, other)
    assert expired.status_code == 410 and expired.json() == {"code": "EXPIRED", "retryable": False}


def approved(api, admin):
    p = start(api, requested_targets=["secret"])
    result = api.post(decision_path(p), headers=admin, json=approval(p))
    assert result.json() == {"state": "approved"}
    return p


def test_concurrent_claim_once_uses_only_admin_grant(api, store, admin):
    p = approved(api, admin)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: exchange(api, p), range(4)))
    assert sorted(r.status_code for r in results) == [200, 409, 409, 409]
    for result in results:
        if result.status_code == 409:
            assert result.json() == {"code": "ALREADY_CLAIMED", "retryable": False}
    issued = next(r.json() for r in results if r.status_code == 200)
    assert len({issued["session"], issued["refresh"], p["proof"]}) == 3
    assert issued["home_id"] == store.home_id and issued["app"] == "beer"
    session = bearer(issued["session"])
    identity = api.get("/v1/identity", headers=session)
    assert identity.json() == {"role": "device", "app": "beer", "targets": ["work"],
                               "home_id": store.home_id, "device_id": issued["device_id"]}
    for token in (issued["refresh"], p["proof"]):
        assert api.get("/v1/identity", headers=bearer(token)).status_code == 401
    assert api.post(decision_path(p), headers=session, json=approval(p)).status_code == 403
    assert api.get(LIST, headers=session).status_code == 403


def test_refresh_after_session_expiry_preserves_access_and_rejects_stale_credentials(api, admin, store, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    p = approved(api, admin)
    a = exchange(api, p).json()
    first = store.authenticate(a["session"])
    store.bind(first, "run", "a", target="work")
    for bad in (p["proof"], a["session"]):
        assert api.post(REFRESH, headers=bearer(bad)).status_code == 401
    now += 900
    assert not store.authenticate(a["session"])
    with TestClient(create_managed_app(), base_url="https://testserver") as other:
        renewal = other.post(REFRESH, headers=bearer(a["refresh"]), json={"app": "other", "targets": ["secret"]})
        assert renewal.status_code == 200
        b = renewal.json()
        assert b["device_id"] == a["device_id"] and b["app"] == a["app"]
        assert b["session"] != a["session"] and b["refresh"] != a["refresh"]
        current = store.authenticate(b["session"])
        assert current.targets == ("work",) and store.can_access(current, "run", "a", target="work")
        assert other.post(REFRESH, headers=bearer(b["refresh"])).status_code == 200
        assert not store.authenticate(b["session"])
    c = exchange(api, approved(api, admin)).json()
    now += 30 * 86400
    assert api.post(REFRESH, headers=bearer(c["refresh"])).status_code == 401


def test_admin_revocation_blocks_both_tokens_and_preserves_run_disposition(api, admin, store):
    a = exchange(api, approved(api, admin)).json()
    b = exchange(api, approved(api, admin)).json()
    caller = store.authenticate(a["session"])
    store.bind(caller, "run", "affected", target="work")
    store.bind(caller, "artifact", "private", target="work")
    store.bind(store.authenticate(b["session"]), "run", "unrelated", target="work")
    path = f"/admin/v1/devices/{a['device_id']}/revoke"
    assert api.post(path, headers=bearer(a["session"])).status_code == 403
    for _ in range(2):
        assert api.post(path, headers=admin).json() == {"state": "revoked"}
    with TestClient(create_managed_app(), base_url="https://testserver") as other:
        for url in ("/v1/identity", "/v1/capabilities"):
            assert other.get(url, headers=bearer(a["session"])).status_code == 401
        assert other.post(REFRESH, headers=bearer(a["refresh"])).status_code == 401
        assert not store.can_access(caller, "artifact", "private", target="work")
        with pytest.raises(PermissionError):
            store.bind(caller, "run", "late", target="work")
        assert store.authenticate(b["session"]) is not None
        report = other.get(LIST, headers=admin)
        assert all(token not in report.text for token in (b["session"], b["refresh"], a["session"], a["refresh"]))
        assert {d["device_id"]: d["state"] for d in report.json()["devices"]} == {
            a["device_id"]: "revoked", b["device_id"]: "active"}
        task, = report.json()["dispositions"]
        assert task["device_id"] == a["device_id"] and task["run_id"] == "affected"
        assert task["reason"] == "admin" and task["state"] == "review_required" and task["revoked_at"] > 0


def test_refresh_race_revokes_compromised_installation(api, admin, store):
    a = exchange(api, approved(api, admin)).json()
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: api.post(REFRESH, headers=bearer(a["refresh"])), range(2)))
    assert sorted(r.status_code for r in results) == [200, 401]
    b = next(r.json() for r in results if r.status_code == 200)
    assert not store.authenticate(b["session"])
    assert api.post(REFRESH, headers=bearer(b["refresh"])).status_code == 401
    device, = api.get(LIST, headers=admin).json()["devices"]
    assert device["state"] == "revoked" and device["reason"] == "refresh_replay"


RENEWAL = "r" * 43


def renew(api, token, key=RENEWAL):
    return api.post(REFRESH, headers=bearer(token) | {"Idempotency-Key": key})


def test_lost_renewal_reply_can_be_retried_with_same_key(api, admin, store, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    a = exchange(api, approved(api, admin)).json()
    b = renew(api, a["refresh"]).json()
    now += 7200
    assert not store.authenticate(b["session"])
    with TestClient(create_managed_app(), base_url="https://testserver") as other:
        # 迟到或并发的同一请求也得到同一组凭据，不会让已收到的那组失效。
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: renew(other, a["refresh"]), range(4)))
        assert [r.status_code for r in results] == [200] * 4
        assert all(r.json() == b for r in results)
        assert store.authenticate(b["session"]).device_id == a["device_id"]
        c = renew(other, b["refresh"], "s" * 43).json()
    assert len({t[k] for t in (a, b, c) for k in ("session", "refresh")}) == 6
    assert store.authenticate(c["session"]) and not store.authenticate(b["session"])


@pytest.mark.parametrize("case", ["other key", "no key", "already rotated"])
def test_spent_refresh_without_matching_pending_renewal_still_revokes(api, admin, store, case):
    a = exchange(api, approved(api, admin)).json()
    b = renew(api, a["refresh"]).json()
    if case == "already rotated":
        b = renew(api, b["refresh"], "s" * 43).json()
    retry = (api.post(REFRESH, headers=bearer(a["refresh"])) if case == "no key"
             else renew(api, a["refresh"], "x" * 43 if case == "other key" else RENEWAL))
    assert retry.status_code == 401
    assert not store.authenticate(b["session"])
    device, = api.get(LIST, headers=admin).json()["devices"]
    assert device["reason"] == "refresh_replay"


def test_revoked_device_cannot_retry_renewal(api, admin, store):
    a = exchange(api, approved(api, admin)).json()
    b = renew(api, a["refresh"]).json()
    api.post(f"/admin/v1/devices/{a['device_id']}/revoke", headers=admin)
    assert renew(api, a["refresh"]).status_code == 401
    assert not store.authenticate(b["session"])


def test_malformed_renewal_key_is_rejected_without_spending_token(api, admin):
    a = exchange(api, approved(api, admin)).json()
    for bad in ("", "short", "r" * 44, "~" * 43):
        assert renew(api, a["refresh"], bad).status_code == 400
    twice = [*bearer(a["refresh"]).items(), ("Idempotency-Key", RENEWAL), ("Idempotency-Key", RENEWAL)]
    assert api.post(REFRESH, headers=twice).status_code == 400
    assert renew(api, a["refresh"]).status_code == 200


def test_refresh_bursts_back_off_without_spending_token(api, admin, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    issued = exchange(api, approved(api, admin)).json()
    for _ in range(5):
        issued = api.post(REFRESH, headers=bearer(issued["refresh"])).json()
    headers = bearer(issued["refresh"])
    response = api.post(REFRESH, headers=headers)
    assert response.status_code == 429 and response.headers["retry-after"] == "60"
    now += 60
    assert api.post(REFRESH, headers=headers).status_code == 200


def test_no_store_and_exact_https_routes_for_unauthorized_or_ambiguous_requests(api, admin):
    p = approved(api, admin)
    path = f"{START}/{p['pairing_id']}/exchange"
    proof = bearer(p["proof"])
    for result in (
        api.get("/v1/capabilities"), api.get("/v1/capabilities", headers=admin),
        api.get("/v1/identity", headers=proof), api.post(path + "/extra", headers=proof),
        api.post("http://testserver" + path, headers=proof),
        api.post(path, headers=list(proof.items()) * 2),
        api.post(REFRESH, headers=proof),
        api.post("http://testserver" + REFRESH, headers=proof),
        api.post(REFRESH + "/extra", headers=proof),
        api.get("/admin/v1/pairings"),
    ):
        assert result.status_code in (401, 403)
        assert result.headers["cache-control"] == "no-store"
    assert exchange(api, p).status_code == 200


def test_page_exposes_only_a_https_shell_and_fresh_nonce(api, admin):
    path = "/manage/pairings"
    p = start(api)
    assert api.get("http://testserver" + path).status_code == 403
    shell = api.get(path)
    assert shell.status_code == 200 and shell.headers["cache-control"] == "no-store"
    policy = shell.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy and "default-src 'none'" in policy
    assert shell.headers["referrer-policy"] == "no-referrer"
    assert shell.headers["x-content-type-options"] == "nosniff"
    nonce = re.search(r"script-src 'nonce-([^']+)'", policy)[1]
    assert f'<script nonce="{nonce}">' in shell.text
    assert nonce not in api.get(path, headers=admin).text
    assert 'href="/manage"' in shell.text and 'type="password"' in shell.text
    for unwanted in (p["proof"], p["check_code"], p["pairing_id"], "innerHTML", "localStorage", "sessionStorage"):
        assert unwanted not in shell.text


def test_application_never_publishes_credentials(store, monkeypatch):
    admin = store.local_admin()
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "https://voice.invalid")
    monkeypatch.setenv("HOME_BEEBOX_TOKEN", "synthetic-voice")
    monkeypatch.setenv("HOME_BREW_TOKEN", "synthetic-content")
    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        for extra in ({"device": "电脑 " + admin}, {"app": "synthetic-voice"},
                      {"requested_targets": ["work", "synthetic-content"]}):
            result = client.post(START, json=DEVICE | extra)
            assert result.status_code == 400
            assert result.json() == {"code": "INVALID_REQUEST", "retryable": False}
        assert client.get(LIST, headers=bearer(admin)).json()["requests"] == []


def test_approval_never_discloses_credentials_to_the_applicant(store, monkeypatch):
    monkeypatch.setenv("HOME_BREW_BASE_URL", "https://content.invalid")
    monkeypatch.setenv("HOME_BREW_TOKEN", "synthetic-content")
    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        p = start(client)
        token = store.local_admin()
        admin = bearer(token)
        for extra in ({"targets": ["work", "inbox-" + token]}, {"targets": ["synthetic-content"]},
                      {"app": "synthetic-content"}):
            result = client.post(decision_path(p), headers=admin, json=approval(p) | extra)
            assert result.status_code == 400
            assert result.json() == {"code": "INVALID_REQUEST", "retryable": False}
        assert exchange(client, p).json()["code"] == "PENDING"
        assert client.post(decision_path(p), headers=admin, json=approval(p)).status_code == 200
        session = exchange(client, p).json()["session"]
        assert client.get("/v1/identity", headers=bearer(session)).json()["targets"] == ["work"]


def test_duplicate_content_type_cannot_start_or_approve_a_pairing(api, admin):
    headers = [("content-type", "application/json"), ("content-type", "text/plain")]
    assert api.post(START, headers=headers, json=DEVICE).status_code == 415
    p = start(api)
    result = api.post(decision_path(p), headers=headers + list(admin.items()), json=approval(p))
    assert result.status_code == 415
    assert exchange(api, p).json()["code"] == "PENDING"


def test_claim_and_renewal_issue_distinct_long_tokens_with_v1_lifetimes(api, admin):
    first = exchange(api, approved(api, admin)).json()
    next_pair = api.post(REFRESH, headers=bearer(first["refresh"])).json()
    credentials = set()
    for pair in (first, next_pair):
        assert pair["expires_in_seconds"] == 900
        assert pair["refresh_expires_in_seconds"] == 2592000
        for key in ("session", "refresh"):
            length = len(pair[key])
            assert length >= 48
            credentials.add(pair[key])
    assert len(credentials) == 4


def test_other_devices_credentials_cannot_be_published_by_pairing(api, admin, tmp_path):
    first = exchange(api, approved(api, admin)).json()
    rotated = api.post(REFRESH, headers=bearer(first["refresh"])).json()
    other = start(api)
    applicant = start(api)
    secrets = [first["session"], first["refresh"], rotated["session"], rotated["refresh"], other["proof"]]
    for value in secrets:
        embedded = "x-" + value + "-x"
        for extra in ({"device": "电脑 " + embedded}, {"app": embedded}, {"requested_targets": [embedded]}):
            response = api.post(START, json=DEVICE | extra)
            assert response.status_code == 400
            assert value not in response.text
        for extra in ({"app": embedded}, {"targets": [embedded]}):
            response = api.post(decision_path(applicant), headers=admin, json=approval(applicant) | extra)
            assert response.status_code == 400
            assert value not in response.text
    assert api.post(decision_path(applicant), headers=admin, json=approval(applicant)).status_code == 200
    device = exchange(api, applicant).json()
    assert api.get("/v1/identity", headers=bearer(device["session"])).json()["targets"] == ["work"]
    overview = api.get(LIST, headers=admin).text
    stored = (tmp_path / "managed.sqlite").read_bytes()
    assert all(secret not in overview and secret.encode() not in stored for secret in secrets)


def audit_events(store):
    with store.transaction(write=False) as db:
        return [dict(r) for r in db.execute("SELECT * FROM home_pairing_audit ORDER BY event_id")]


def test_audit_keeps_only_committed_decisions_after_request_cleanup(api, admin, store, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    accept, reject = start(api), start(api)
    now += 10
    decided_at = now
    assert api.post(decision_path(accept), headers=admin, json=approval(accept)).status_code == 200
    assert api.post(decision_path(accept, "deny"), headers=admin).status_code == 409
    assert api.post(decision_path(reject, "deny"), headers=admin).status_code == 200
    now += 3600
    start(api)
    assert exchange(api, accept).status_code == 403
    assert exchange(api, reject).status_code == 403
    assert audit_events(store) == [
        {"event_id": 1, "occurred_at": decided_at, "actor": "admin", "action": "approve",
         "result": "approved", "pairing_id": accept["pairing_id"], "device_id": None},
        {"event_id": 2, "occurred_at": decided_at, "actor": "admin", "action": "deny",
         "result": "denied", "pairing_id": reject["pairing_id"], "device_id": None},
    ]


@pytest.mark.parametrize("actor", ["admin", "system"])
def test_audit_links_claim_to_first_revocation_only(api, admin, store, actor, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    request = approved(api, admin)
    issued = exchange(api, request).json()
    assert exchange(api, request).status_code == 409
    device = issued["device_id"]
    now += 3600
    start(api)
    if actor == "system":
        proof = bearer(issued["refresh"])
        assert api.post(REFRESH, headers=proof).status_code == 200
        assert api.post(REFRESH, headers=proof).status_code == 401
    path = f"/admin/v1/devices/{device}/revoke"
    for _ in range(2):
        assert api.post(path, headers=admin).status_code == 200
    events = audit_events(store)
    assert [(e["actor"], e["action"], e["result"], e["pairing_id"], e["device_id"]) for e in events] == [
        ("admin", "approve", "approved", request["pairing_id"], None),
        ("applicant", "claim", "claimed", request["pairing_id"], device),
        (actor, "revoke" if actor == "admin" else "refresh_replay", "revoked", request["pairing_id"], device),
    ]
    assert events[-1]["occurred_at"] == now


@pytest.mark.parametrize("failure", ["ABORT, 'audit unavailable'", "IGNORE"])
def test_missing_audit_write_rolls_back_approval(api, store, admin, failure):
    p = start(api)
    with store.transaction() as db:
        db.execute(f"""CREATE TRIGGER refuse_audit BEFORE INSERT ON home_pairing_audit
                       BEGIN SELECT RAISE({failure}); END""")
    with TestClient(create_managed_app(), base_url="https://testserver", raise_server_exceptions=False) as failing:
        response = failing.post(decision_path(p), headers=admin, json=approval(p))
        assert response.status_code == 500
    assert exchange(api, p).json()["code"] == "PENDING"
    assert audit_events(store) == []
