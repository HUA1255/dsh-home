import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def business(client, headers):
    """节点提供的操作。原样收件始终可用，不参与节点状态的判断。"""
    operations = client.get("/v1/capabilities", headers=headers).json()["operations"]
    return [op for op in operations if op["id"] != "inbox.store"]


def revoke(client, admin, headers):
    device = client.get("/v1/identity", headers=headers).json()["device_id"]
    assert client.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin)).status_code == 200


def stopped(client, admin, run):
    """设备撤销后不能再查运行，改由管理员核对停止原因。"""
    deadline = time.monotonic() + 5
    while True:
        runs = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
        entry = next(row for row in runs if row["run_id"] == run["run_id"])
        if entry["status"] == "waiting":
            return entry
        assert time.monotonic() < deadline, entry
        time.sleep(.03)


KEY = "home-test-key"
AUTH = bearer(KEY)


@pytest.fixture(autouse=True)
def isolate_storage(monkeypatch):
    monkeypatch.setattr("home_service.article.RESEND_DELAY", 0)
    for key in ("WEBDAV_URL", "WEBDAV_USER", "WEBDAV_PASSWORD", "WEBDAV_ROOT",
                "ORIGINALS_DIR"):
        monkeypatch.delenv("HOME_" + key, raising=False)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / "home.sqlite3"
    monkeypatch.setenv("HOME_DB_PATH", str(path))
    monkeypatch.setenv("HOME_ACCESS_KEY", KEY)
    return SimpleNamespace(db_path=path, access_key=KEY)


@pytest.fixture
def start(settings):
    def start_client():
        settings.db_path.touch(exist_ok=True)
        IdentityStore(settings.db_path, migrate=True)
        return TestClient(create_managed_app())
    return start_client


@pytest.fixture
def client(start):
    with start() as c:
        yield c
