"""只用 HTTPS 测试入口、临时库与合成原件。"""

import pytest
from fastapi.testclient import TestClient

from home_service.identity import create_managed_app

from .conftest import bearer
from .test_inbox import (ORIGINAL, admin, change, client, device, identities, offer, plan,
                         submission, submit)


@pytest.fixture
def run(client, device, submission):
    response = submit(client, device, submission)
    assert response.status_code == 202
    return response.json()


def result(client, device, run, **params):
    return client.get(run["status_url"] + "/result", params=params, headers=device)


def test_only_accepted_original_has_a_stable_manifest(client, device, submission):
    response = submit(client, device, submission).json()
    first = result(client, device, response)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    body = first.json()
    assert body["run_id"] == response["run_id"] and body["manifest_version"] == 1
    assert body["target"] == "work" and body["delivery_id"] and body["expires_at"].endswith("Z")
    assert body["missing"] == [] and body["source"] == {"kind": "file", **submission["input"]}
    [artifact] = body["artifacts"]
    assert artifact["id"] and artifact["id"] != submission["input"]["file_id"]
    assert artifact == {"id": artifact["id"], "role": "original", "media_type": "application/octet-stream",
                        "bytes": 8, "sha256": ORIGINAL["sha256"]}
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert result(restarted, device, response).json() == body


def listed(client, device, **params):
    response = client.get("/v1/deliveries", params=params, headers=device)
    assert response.status_code == 200
    return response.json()["deliveries"]


def test_listing_is_private_even_for_devices_with_same_app_and_target(client, device, admin, identities, submission):
    assert listed(client, device) == []
    run = submit(client, device, submission).json()
    [item] = listed(client, device, target="work")
    assert item == {"run_id": run["run_id"], "manifest_version": 1, "target": "work",
                    "status": "pending", "delivery_id": result(client, device, run).json()["delivery_id"]}
    assert listed(client, device) == [item]
    assert listed(client, device, target="other") == []
    assert client.get("/v1/deliveries?target=work&target=other", headers=device).status_code == 400
    for app in ["beer", "agent"]:
        other = bearer(identities.approve_device(admin, app=app, targets=["work"]))
        assert listed(client, other) == []
        assert result(client, other, run).status_code == 403
    assert change(client, admin, 1, "revoke").status_code == 200
    assert listed(client, device) == []
    assert result(client, device, run).status_code == 403


def test_admin_sees_revocation_before_first_listing_without_registering_delivery(client, device, admin, run):
    device_id = client.get("/v1/identity", headers=device).json()["device_id"]

    def preview():
        [entry] = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
        assert entry["run_id"] == run["run_id"]
        [item] = entry["deliveries"]
        assert item["device_id"] == device_id and item["status"] == "pending"
        assert "delivery_id" not in item
        return item

    before = preview()
    assert client.post(f"/admin/v1/devices/{device_id}/revoke", headers=bearer(admin)).status_code == 200
    assert preview()["revoked"] is True
    assert before["revoked"] is False


def content(manifest):
    return "/v1/artifacts/" + manifest["artifacts"][0]["id"] + "/content"


@pytest.fixture
def manifest(client, device, run):
    return result(client, device, run).json()


def test_only_owner_can_download_verified_bytes(client, device, admin, identities, manifest, tmp_path):
    path = content(manifest)
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    for headers in (other, bearer(admin)):
        assert client.get(path, headers=headers).status_code == 403
    response = client.get(path, headers=device)
    assert response.content == b"original"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == "8"
    assert response.headers["content-disposition"] == "attachment"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    local = tmp_path / "home.sqlite3.inbox" / manifest["source"]["file_id"]
    local.write_bytes(b"changed!")
    assert client.get(path, headers=device).json()["code"] == "FILE_CHANGED"
    local.unlink()
    private = tmp_path / "private"
    private.write_bytes(b"original")
    local.symlink_to(private)
    assert client.get(path, headers=device).status_code == 503
    assert change(client, admin, 1, "revoke").status_code == 200
    assert client.get(path, headers=device).status_code == 403


def test_stream_rechecks_authorization_between_chunks(client, device, admin, offer):
    import asyncio
    import hashlib

    from .test_inbox import confirm, intent, upload

    data = b"x" * (2 * 1024**2)
    form = {**intent(offer), "input": {"kind": "file", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}}
    plan = client.post("/v1/plans", headers=device, json=form).json()
    assert confirm(client, device, plan).status_code == 200
    file = upload(client, device, plan, data).json()
    run = submit(client, device, {**intent(offer), "input": file, "plan_id": plan["plan_id"], "request_id": "r"}).json()
    path = content(result(client, device, run).json())
    scope = {"type": "http", "method": "GET", "path": path, "scheme": "https", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in device.items()]}
    received = 0

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        nonlocal received
        if message.get("body"):
            if not received:
                assert change(client, admin, 1, "revoke").status_code == 200
            received += len(message["body"])

    asyncio.run(client.app(scope, receive, send))
    assert 0 < received < len(data)


def ack(client, device, manifest, **changes):
    body = {key: manifest[key] for key in ("delivery_id", "target", "manifest_version")}
    return client.post(f"/v1/deliveries/{body['delivery_id']}/ack", headers=device, json={**body, **changes})


def test_atomic_ack_replay_and_legacy_isolation(client, device, identities, admin, manifest, start):
    from concurrent.futures import ThreadPoolExecutor

    from .conftest import AUTH

    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    assert ack(client, other, manifest).status_code == 403
    assert ack(client, device, manifest, manifest_version=True).status_code == 400
    assert ack(client, device, manifest, path="/private").status_code == 400
    for invalid in ({"target": "other"}, {"delivery_id": "f" * 32}, {"manifest_version": 2}):
        response = ack(client, device, manifest, **invalid)
        assert response.status_code == 409 and response.json()["code"] == "DELIVERY_MISMATCH"
    stored = f"/recordings/{manifest['run_id']}/stored"
    assert client.post(stored, headers=device).status_code == 404
    with start() as legacy:
        assert legacy.post(stored, headers=AUTH).status_code == 404
        assert ack(legacy, AUTH, manifest).status_code == 403
    assert listed(client, device)[0]["status"] == "pending"
    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = list(workers.map(lambda _: ack(client, device, manifest).json(), range(4)))
    receipt = receipts[0]
    assert receipt["receipt_id"] and receipts == [receipt] * 4
    assert receipt == {**{k: manifest[k] for k in ("delivery_id", "target", "manifest_version")},
                       "receipt_id": receipt["receipt_id"]}
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert listed(restarted, device)[0]["status"] == "acknowledged"
        assert ack(restarted, device, manifest).json() == receipt
        assert restarted.get(content(manifest), headers=device).content == b"original"


def approve(client, headers, run, device, **changes):
    identity = client.get("/v1/identity", headers=device).json()
    form = {"device_id": identity["device_id"], "app": identity["app"], "target": "other",
            "manifest_version": 1, **changes}
    return client.post("/admin/v1/runs/" + run["run_id"] + "/redeliver", json=form, headers=headers)


def claim(client, device, delivery):
    return client.get("/v1/deliveries/" + delivery["delivery_id"] + "/result", headers=device)


def test_only_admin_can_deliver_to_a_second_approved_target(client, device, admin, run, manifest):
    assert approve(client, device, run, device).status_code == 403
    assert approve(client, bearer(admin), run, device).status_code == 403
    assert change(client, admin, 1, target="other").status_code == 200
    assert listed(client, device, target="other") == []
    assert approve(client, bearer(admin), run, device, manifest_version=2).status_code == 409
    created = approve(client, bearer(admin), run, device)
    assert created.status_code == 200
    assert approve(client, bearer(admin), run, device).json() == created.json()
    [second] = listed(client, device, target="other")
    assert second == created.json() and second["delivery_id"] != manifest["delivery_id"]
    assert result(client, device, run).json() == manifest
    copy = claim(client, device, second).json()
    assert content(copy) != content(manifest)
    first = ack(client, device, manifest).json()
    assert [d["status"] for d in listed(client, device)] == ["acknowledged", "pending"]
    assert client.get(content(copy), headers=device).content == b"original"
    assert ack(client, device, copy).json()["receipt_id"] != first["receipt_id"]
    assert client.get(content(manifest), headers=device).content == b"original"
    assert change(client, admin, 2, "revoke", target="other").status_code == 200
    assert claim(client, device, second).status_code == 403
    assert client.get(content(copy), headers=device).status_code == 403
    assert ack(client, device, copy).status_code == 403
    assert ack(client, device, manifest).json() == first


def test_cross_device_delivery_cannot_read_source_run(client, device, admin, identities, run, manifest):
    def pair(app, target):
        return bearer(identities.approve_device(admin, app=app, targets=[target]))

    second = pair("beer", "work")
    wrong_target = pair("beer", "other")
    other_app = pair("agent", "work")
    for recipient in (wrong_target, other_app):
        assert approve(client, bearer(admin), run, recipient, target="work").status_code == 403
        assert approve(client, bearer(admin), run, recipient, target="work", app="beer").status_code == 403
    assert listed(client, second) == []
    created = approve(client, bearer(admin), run, second, target="work")
    assert created.status_code == 200
    assert listed(client, second) == [created.json()]
    assert result(client, second, run).status_code == 403
    assert client.get(run["status_url"], headers=second).status_code == 403
    assert client.get("/v1/runs?request_id=run-1", headers=second).json() == {"runs": []}
    assert claim(client, second, manifest).status_code == 403
    assert ack(client, second, manifest).status_code == 403
    assert client.get(content(manifest), headers=second).status_code == 403
    copy = claim(client, second, created.json()).json()
    assert claim(client, device, copy).status_code == 403
    assert client.get(content(copy), headers=second).content == b"original"
    assert ack(client, second, copy).status_code == 200
    assert listed(client, device)[0]["status"] == "pending"
    second_id = client.get("/v1/identity", headers=second).json()["device_id"]
    assert client.post(f"/admin/v1/devices/{second_id}/revoke", headers=bearer(admin)).status_code == 200
    assert claim(client, second, copy).status_code == 401
    assert approve(client, bearer(admin), run, device, device_id=second_id, target="work").status_code == 403


@pytest.mark.parametrize("confirmed", [False, True])
def test_expiry_is_visible_and_never_destroys_receipts_or_files(client, admin, monkeypatch, confirmed, tmp_path):
    import time
    from datetime import datetime

    from .test_inbox import confirm, intent, offers, upload
    from .test_pairing import approved, exchange

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    pair = exchange(client, approved(client, bearer(admin))).json()
    user = bearer(pair["session"])
    assert change(client, admin).status_code == 200
    form = intent(offers(client, user)[0])
    plan = client.post("/v1/plans", headers=user, json=form).json()
    assert confirm(client, user, plan).status_code == 200
    file = upload(client, user, plan).json()
    run = submit(client, user, {**form, "input": file, "plan_id": plan["plan_id"], "request_id": "r"}).json()
    original = result(client, user, run).json()
    if confirmed:
        receipt = ack(client, user, original).json()
    now += 7 * 86400
    assert datetime.fromisoformat(original["expires_at"]).timestamp() == now
    refresh = client.post("/v1/sessions/refresh", headers=bearer(pair["refresh"])).json()
    user = bearer(refresh["session"])
    [item] = listed(client, user)
    assert item["status"] == ("acknowledged" if confirmed else "expired")
    for response in [result(client, user, run), claim(client, user, original),
                     client.get(content(original), headers=user)]:
        assert response.status_code == 410 and response.json()["code"] == "ARTIFACT_EXPIRED"
    replay = ack(client, user, original)
    if confirmed:
        assert replay.json() == receipt
    else:
        assert replay.status_code == 410
    assert (tmp_path / "home.sqlite3.inbox" / file["file_id"]).read_bytes() == b"original"


def test_listing_accepts_full_target_identifier_but_no_ambiguous_scope(client, device, admin, identities, run):
    target = "archive.a"
    assert change(client, admin, 1, target=target).status_code == 200
    user = bearer(identities.approve_device(admin, app="beer", targets=[target]))
    response = approve(client, bearer(admin), run, user, target=target)
    assert response.status_code == 200
    assert listed(client, user, target=target) == [response.json()]
    for query in ["?target=_", "?target=.", "?device_id=owner", "?target=work&target=other"]:
        assert client.get("/v1/deliveries" + query, headers=user).status_code == 400


def test_no_implicit_target_override_on_fixed_delivery_routes(client, device, run, manifest):
    assert result(client, device, run, target="other").status_code == 400
    assert client.get(content(manifest) + "?target=other", headers=device).status_code == 400
    base = "/v1/deliveries/" + manifest["delivery_id"]
    assert client.get(base + "/result?target=other", headers=device).status_code == 400
    body = {key: manifest[key] for key in ("delivery_id", "target", "manifest_version")}
    assert client.post(base + "/ack?target=other", headers=device, json=body).status_code == 400
    assert listed(client, device)[0]["status"] == "pending"
