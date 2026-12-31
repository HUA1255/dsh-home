"""独立 HTTPS 入口，不需要节点、旧密钥或真实原件。"""

import pytest
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app

from .conftest import bearer

ADMIN = "/admin/v1/inbox"


@pytest.fixture
def identities(tmp_path, monkeypatch):
    db = tmp_path / "home.sqlite3"
    db.touch()
    monkeypatch.setenv("HOME_DB_PATH", str(db))
    for node in ("BEEBOX", "BREW"):
        monkeypatch.delenv(f"HOME_{node}_BASE_URL", raising=False)
        monkeypatch.delenv(f"HOME_{node}_TOKEN", raising=False)
    return IdentityStore(db, migrate=True)


@pytest.fixture
def admin(identities):
    return identities.local_admin()


@pytest.fixture
def device(identities, admin):
    return bearer(identities.approve_device(admin, app="beer", targets=["work", "other"]))


@pytest.fixture
def client(identities):
    with TestClient(create_managed_app(), base_url="https://testserver") as c:
        yield c


def change(client, admin, revision=0, action="grant", target="work"):
    return client.post(f"{ADMIN}/{action}", headers=bearer(admin),
                       json={"revision": revision, "app": "beer", "target": target})


def offers(client, device):
    return client.get("/v1/capabilities", headers=device).json()["operations"]


def test_only_granted_app_and_paired_target_can_see_inbox(client, identities, admin, device):
    assert offers(client, device) == []
    assert client.get(ADMIN, headers=device).status_code == 403
    assert client.get(ADMIN, headers=bearer(admin)).json() == {"revision": 0, "grants": []}
    assert change(client, admin).json() == {"revision": 1, "grants": [{"app": "beer", "target": "work"}]}
    [offer] = offers(client, device)
    assert offer["id"] == "inbox.store" and offer["state"] == "ready"
    assert offer["delivery_targets"] == ["work"] and offer["approval"] == "per_run"
    for app, target in [("agent", "work"), ("beer", "other")]:
        assert offers(client, bearer(identities.approve_device(admin, app=app, targets=[target]))) == []
    assert change(client, admin, 0, "revoke").status_code == 409
    assert change(client, admin, 1, "revoke").status_code == 200
    assert offers(client, device) == []


@pytest.fixture
def offer(client, admin, device):
    assert change(client, admin).status_code == 200
    return offers(client, device)[0]


ORIGINAL = {"kind": "file", "bytes": 8, "sha256": "0682c5f2076f099c34cfdd15a9e063849ed437a49677e6fcc5b4198c76575be5"}


def intent(offer):
    return {"operation": "inbox.store", "major": 1, "offer_revision": offer["offer_revision"],
            "input": ORIGINAL, "options": {}, "delivery_target": "work"}


@pytest.fixture
def plan(client, device, offer):
    response = client.post("/v1/plans", headers=device, json=intent(offer))
    assert response.status_code == 200
    return response.json()


def confirm(client, device, plan, **changes):
    response = {"approved": True, "plan_digest": plan["plan_digest"], **changes}
    return client.post(f"/v1/plans/{plan['plan_id']}/confirm", headers=device, json=response)


def test_plan_discloses_local_only_and_confirmation_binds_metadata(client, device, offer, plan, admin):
    assert plan["input"] == ORIGINAL and plan["delivery_target"] == "work"
    assert plan["disclosures"] == [{"material": "file", "destination": "home 本机收件箱"}]
    assert plan["expires_in_seconds"] == 300 and plan["retention"] == "until_manual_removal"
    for change_to, status in [
        ({"delivery_target": "other"}, 403), ({"device_id": "fake"}, 400),
        ({"input": {**ORIGINAL, "bytes": True}}, 400), ({"options": {"url": "https://example.invalid"}}, 400),
        ({"offer_revision": "a" * 64}, 409), ({"input": {**ORIGINAL, "filename": "../example"}}, 400),
    ]:
        assert client.post("/v1/plans", headers=device, json={**intent(offer), **change_to}).status_code == status
    assert confirm(client, device, plan, approved=1).status_code == 400
    assert confirm(client, device, plan, plan_digest="a" * 64).status_code == 409
    assert confirm(client, device, plan).json() == {"state": "confirmed"}
    assert change(client, admin, 1, "revoke").status_code == 200
    assert confirm(client, device, plan).status_code == 403
    assert change(client, admin, 2).status_code == 200
    assert confirm(client, device, plan).json()["code"] == "OFFER_CHANGED"


def upload(client, device, plan, content=b"original", request_id="up-1"):
    return client.post("/v1/files", content=content, headers={
        **device, "Content-Type": "application/octet-stream", "X-Plan-Id": plan["plan_id"],
        "X-Request-Id": request_id,
    })


def lookup(client, device, kind="files", request_id="up-1"):
    return client.get(f"/v1/{kind}", params={"request_id": request_id}, headers=device).json()[kind]


def test_no_body_before_approval_verified_upload_and_reconciliation(client, identities, admin, device, plan):
    def unreadable():
        raise AssertionError("must not read unapproved body")
        yield

    assert upload(client, device, plan, unreadable()).json()["code"] == "APPROVAL_REQUIRED"
    assert confirm(client, device, plan).status_code == 200
    assert upload(client, device, plan, request_id="../../file").status_code == 400
    assert upload(client, device, plan, b"wrong!!!").status_code == 422
    assert upload(client, device, plan, iter([b"orig", b"inal!"])).status_code == 413
    assert upload(client, device, plan, b"orig").status_code == 422
    assert lookup(client, device) == []
    saved = upload(client, device, plan, iter([b"orig", b"inal"]))
    assert saved.status_code == 201 and saved.json()["file_id"]
    assert lookup(client, device) == [saved.json()]
    assert upload(client, device, plan).json() == saved.json()
    for changed in (b"orig", b"wrong!!!", b"original!"):
        conflict = upload(client, device, plan, changed)
        assert conflict.status_code == 409
        assert conflict.json() == {"code": "REQUEST_CONFLICT", "retryable": False}
        assert lookup(client, device) == [saved.json()]
    assert upload(client, device, plan, request_id="another").status_code == 409
    other = bearer(identities.approve_device(admin, app="beer", targets=["work", "other"]))
    assert lookup(client, other) == []
    assert upload(client, other, plan, unreadable()).status_code == 403
    assert confirm(client, other, plan).status_code == 403


@pytest.fixture
def submission(client, device, plan, offer):
    assert confirm(client, device, plan).status_code == 200
    file = upload(client, device, plan)
    assert file.status_code == 201
    return {**intent(offer), "input": file.json(), "plan_id": plan["plan_id"], "request_id": "run-1"}


def submit(client, device, submission, **changes):
    return client.post("/v1/runs", headers=device, json={**submission, **changes})


def test_only_matching_submission_persists_without_a_node(client, identities, admin, device, submission, tmp_path):
    assert submit(client, device, submission, delivery_target="other").status_code == 409
    assert submit(client, device, submission, input={"file_id": "a" * 32}).status_code == 409
    assert submit(client, device, submission, offer_revision="a" * 64).status_code == 409
    assert lookup(client, device, "runs", "run-1") == []
    response = submit(client, device, submission)
    assert response.status_code == 202
    receipt = response.json()
    assert receipt["status"] == "succeeded"
    assert identities.can_access(identities.authenticate(device["Authorization"].split()[1]),
                                 "run", receipt["run_id"], target="work")
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert lookup(restarted, device, "runs", "run-1") == [receipt]
        assert restarted.get(receipt["status_url"], headers=device).json() == receipt
        assert submit(restarted, device, submission).json() == receipt
        assert submit(restarted, device, submission, request_id="second").status_code == 409
        other = bearer(identities.approve_device(admin, app="beer", targets=["work", "other"]))
        assert submit(restarted, other, submission).status_code == 403
        assert lookup(restarted, other, "runs", "run-1") == []
        assert restarted.get(receipt["status_url"], headers=other).status_code == 403
    assert (tmp_path / "home.sqlite3.inbox" / submission["input"]["file_id"]).read_bytes() == b"original"


def test_expired_unbound_file_cleaned_but_receipt_survives(client, device, submission, offer, tmp_path, monkeypatch):
    import time

    assert submit(client, device, submission).status_code == 202
    pending = client.post("/v1/plans", headers=device, json=intent(offer)).json()
    assert confirm(client, device, pending).status_code == 200
    uploaded = upload(client, device, pending, request_id="pending").json()
    monkeypatch.setattr(time, "time", lambda now=time.time(): now + 301)
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert lookup(restarted, device, "files", "pending") == [{"status": "expired"}]
        retry = {**submission, "plan_id": pending["plan_id"], "input": uploaded, "request_id": "run-2"}
        assert submit(restarted, device, retry).json()["code"] == "PLAN_EXPIRED"
        assert confirm(restarted, device, pending).json()["code"] == "PLAN_EXPIRED"
        assert upload(restarted, device, pending, request_id="pending").json()["code"] == "PLAN_EXPIRED"
        assert submit(restarted, device, submission).json() == lookup(restarted, device, "runs", "run-1")[0]
    assert [p.name for p in (tmp_path / "home.sqlite3.inbox").iterdir()] == [submission["input"]["file_id"]]


def test_low_space_never_accepts_upload_or_run(client, device, plan, offer, monkeypatch):
    import shutil
    from types import SimpleNamespace

    assert confirm(client, device, plan).status_code == 200
    free = 0
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    assert client.post("/v1/plans", headers=device, json=intent(offer)).status_code == 507
    assert upload(client, device, plan).status_code == 507
    assert lookup(client, device) == []
    free = 1024 ** 3
    uploaded = upload(client, device, plan)
    assert uploaded.status_code == 201
    free = 0
    submission = {**intent(offer), "plan_id": plan["plan_id"], "input": uploaded.json(), "request_id": "run-1"}
    assert submit(client, device, submission).status_code == 507
    assert lookup(client, device, "runs", "run-1") == []


def test_flush_failure_leaves_no_receipt_or_temp_file(client, device, plan, tmp_path, monkeypatch):
    import errno
    import os

    assert confirm(client, device, plan).status_code == 200

    def disk_full(fd):
        raise OSError(errno.ENOSPC, "synthetic failure")

    with monkeypatch.context() as fault:
        fault.setattr(os, "fsync", disk_full)
        response = upload(client, device, plan)
    assert response.status_code == 507 and "synthetic" not in response.text
    assert not list((tmp_path / "home.sqlite3.inbox").iterdir())
    assert lookup(client, device) == []
    conflict = upload(client, device, plan, request_id="replacement")
    assert conflict.status_code == 409 and conflict.json()["code"] == "REQUEST_CONFLICT"
    assert upload(client, device, plan).status_code == 201


def test_midstream_revoke_blocks_remaining_body_and_does_not_publish(client, device, plan, admin, tmp_path):
    import asyncio
    import httpx

    assert confirm(client, device, plan).status_code == 200

    async def chunks():
        yield b"ori"
        assert lookup(client, device) == [{"status": "uploading"}]
        assert upload(client, device, plan).json()["code"] == "UPLOAD_IN_PROGRESS"
        assert change(client, admin, 1, "revoke").status_code == 200
        assert client.get("/v1/files?request_id=up-1", headers=device).status_code == 403
        yield b"gi"
        raise AssertionError("must stop consuming after grant is revoked")

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                     base_url="https://testserver") as c:
            return await upload(c, device, plan, chunks())

    assert asyncio.run(send()).status_code == 403
    assert not list((tmp_path / "home.sqlite3.inbox").iterdir())


def test_disconnect_releases_space_but_keeps_request_bound_to_original_plan(client, device, plan, offer, tmp_path):
    import asyncio

    assert confirm(client, device, plan).status_code == 200
    headers = {**device, "Content-Type": "application/octet-stream", "X-Plan-Id": plan["plan_id"],
               "X-Request-Id": "up-1"}
    scope = {"type": "http", "method": "POST", "path": "/v1/files", "scheme": "https", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"ori", "more_body": True}
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    asyncio.run(client.app(scope, receive, send))
    assert not list((tmp_path / "home.sqlite3.inbox").iterdir())
    assert lookup(client, device) == []
    other = client.post("/v1/plans", headers=device, json=intent(offer)).json()
    assert confirm(client, device, other).status_code == 200
    conflict = upload(client, device, other)
    assert conflict.status_code == 409 and conflict.json()["code"] == "REQUEST_CONFLICT"

    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert lookup(restarted, device) == []
        conflict = upload(restarted, device, other)
        assert conflict.status_code == 409 and conflict.json()["code"] == "REQUEST_CONFLICT"
        saved = upload(restarted, device, plan)
        assert saved.status_code == 201
        assert lookup(restarted, device) == [saved.json()]


def test_no_symlink_or_tampered_file_can_be_accepted(client, device, submission, tmp_path):
    local = tmp_path / "home.sqlite3.inbox" / submission["input"]["file_id"]
    local.write_bytes(b"changed!")
    assert submit(client, device, submission).json()["code"] == "FILE_CHANGED"
    private = tmp_path / "other"
    private.write_bytes(b"original")
    local.unlink()
    local.symlink_to(private)
    assert submit(client, device, submission).status_code == 503
    assert lookup(client, device, "runs", "run-1") == []
    assert private.read_bytes() == b"original"


def test_concurrent_submission_can_only_accept_once(client, device, submission):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=6) as workers:
        responses = list(workers.map(lambda _: submit(client, device, submission), range(6)))
    assert all(r.status_code == 202 for r in responses)
    assert len({r.json()["run_id"] for r in responses}) == 1
    assert lookup(client, device, "runs", "run-1") == [responses[0].json()]


def test_request_identifiers_cannot_store_credentials(client, device, admin, plan, offer):
    assert confirm(client, device, plan).status_code == 200
    assert upload(client, device, plan, request_id=f"id-{admin}").status_code == 400
    uploaded = upload(client, device, plan)
    assert uploaded.status_code == 201
    submission = {**intent(offer), "plan_id": plan["plan_id"], "input": uploaded.json(), "request_id": admin}
    assert submit(client, device, submission).status_code == 400


def test_unbound_plan_limit_is_per_device(client, identities, admin, device, offer):
    for _ in range(64):
        assert client.post("/v1/plans", headers=device, json=intent(offer)).status_code == 200
    assert client.post("/v1/plans", headers=device, json=intent(offer)).status_code == 429
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    assert client.post("/v1/plans", headers=other, json=intent(offers(client, other)[0])).status_code == 200


def test_expanded_scope_cannot_reuse_uploaded_plan(client, device, admin, submission):
    assert change(client, admin, 1, target="other").status_code == 200
    assert submit(client, device, submission).json()["code"] == "OFFER_CHANGED"
    assert lookup(client, device, "runs", "run-1") == []


def test_private_storage_root_must_not_follow_external_directory(client, device, offer, tmp_path):
    external = tmp_path / "other"
    external.mkdir(mode=0o700)
    (tmp_path / "home.sqlite3.inbox").symlink_to(external, target_is_directory=True)
    response = client.post("/v1/plans", headers=device, json=intent(offer))
    assert response.status_code == 503 and str(external) not in response.text
    assert not list(external.iterdir())
