"""无节点、无提交权限的合成设备也可以交接已有目标。"""

from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from home_service.identity import create_managed_app

from .conftest import bearer
from .test_inbox import admin, client, device, identities


def writer(client, device, action, grant="a", target="work"):
    return client.post("/v1/deliveries/writer", headers=device,
                       json={"target": target, "action": action, "grant_id": grant * 32})


def test_one_writer_per_target_across_profiles_devices_and_restarts(client, device, identities, admin):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    assert writer(client, other, "acquire", target="other").status_code == 403
    assert writer(client, bearer(admin), "acquire").status_code == 403
    assert writer(client, device, "check").status_code == 409
    assert writer(client, device, "acquire").json() == {"target": "work", "grant_id": "a" * 32, "state": "active"}
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert writer(restarted, device, "check").status_code == 200
        assert writer(restarted, device, "acquire").status_code == 200
        assert writer(restarted, device, "acquire", "b").status_code == 409
        assert writer(restarted, other, "acquire", "c").status_code == 409
        assert writer(restarted, other, "release").status_code == 409
        assert writer(restarted, device, "release", "b").status_code == 200
        assert writer(restarted, device, "check").status_code == 200
        assert writer(restarted, device, "acquire", "d", "other").status_code == 200
        assert writer(restarted, device, "release").json()["state"] == "released"
        assert writer(restarted, device, "acquire").status_code == 409
        assert writer(restarted, other, "acquire", "e").status_code == 200
        assert writer(restarted, device, "check").status_code == 409
        assert writer(restarted, device, "release").status_code == 200
        assert writer(restarted, other, "check", "e").status_code == 200


def test_concurrent_claim_then_revoke_without_taking_over_live_device(client, device, identities, admin):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    claims = [(device, "a"), (other, "b")]
    with ThreadPoolExecutor(2) as workers:
        attempts = list(workers.map(lambda args: writer(client, args[0], "acquire", args[1]), claims))
    assert sorted(r.status_code for r in attempts) == [200, 409]
    if attempts[0].status_code == 409:
        claims.reverse()
    (winner, old), (next_device, new) = claims
    assert client.get("/v1/deliveries?target=work", headers=next_device).status_code == 200
    current = client.get("/v1/identity", headers=winner).json()["device_id"]
    assert client.post(f"/admin/v1/devices/{current}/revoke", headers=bearer(admin)).status_code == 200
    assert writer(client, winner, "check", old).status_code == 401
    assert writer(client, next_device, "acquire", new).status_code == 200
    assert writer(client, winner, "release", old).status_code == 401
    assert writer(client, next_device, "check", new).status_code == 200


def test_release_arrives_before_claim_is_durable_and_device_scoped(client, device, identities, admin):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    assert writer(client, other, "release", target="other").status_code == 403
    assert writer(client, device, "release").json() == {
        "target": "work", "grant_id": "a" * 32, "state": "released"}
    with TestClient(create_managed_app(), base_url="https://testserver") as restarted:
        assert writer(restarted, device, "release").status_code == 200
        assert writer(restarted, device, "acquire").status_code == 409
        # 其他设备不能提前注销本机尚未到达的申请，亦不能撤销本机已有授权。
        assert writer(restarted, other, "release", "b").status_code == 200
        assert writer(restarted, device, "acquire", "b").status_code == 200
        assert writer(restarted, other, "release", "b").status_code == 409
        assert writer(restarted, device, "release", "b", "other").status_code == 409
        assert writer(restarted, device, "check", "b").status_code == 200
        assert writer(restarted, device, "release", "b").status_code == 200
        assert writer(restarted, device, "acquire").status_code == 409
        assert writer(restarted, other, "acquire", "c").status_code == 200
