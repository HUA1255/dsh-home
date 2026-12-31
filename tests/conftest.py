from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


KEY = "home-test-key"
AUTH = bearer(KEY)


@pytest.fixture(autouse=True)
def isolate_storage(monkeypatch):
    for key in ("WEBDAV_URL", "WEBDAV_USER", "WEBDAV_PASSWORD", "WEBDAV_ROOT",
                "HISTORY_DEVICE_ID", "ORIGINALS_DIR"):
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
