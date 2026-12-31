"""独立 HTTPS 入口只读取已升级库，不承接旧业务。"""

import plistlib
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from home_service.identity import IdentityStore, create_managed_app

from .conftest import AUTH, bearer


@pytest.fixture
def identities(tmp_path, monkeypatch):
    database = tmp_path / "home.sqlite3"
    database.touch()
    monkeypatch.setenv("HOME_DB_PATH", str(database))
    monkeypatch.delenv("HOME_ACCESS_KEY", raising=False)
    return IdentityStore(database, migrate=True)


def test_managed_entry_serves_only_the_two_authenticated_roles(identities):
    admin = identities.local_admin()
    device = identities.approve_device(admin, app="beer", targets=["work"])
    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        for path, role, valid, wrong in [
            ("/admin/v1/identity", "admin", admin, device),
            ("/v1/identity", "device", device, admin),
        ]:
            response = client.get(path, headers=bearer(valid))
            assert response.status_code == 200
            assert response.json()["home_id"] == identities.home_id
            assert response.json()["role"] == role
            assert client.get(path, headers=bearer(wrong)).status_code == 403
            assert client.get(path, headers=AUTH).status_code == 401
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"Tailscale-User-Login": "admin"}).status_code == 401
        for path in ["/health", "/recordings", "/links/platforms", "/essays", "/docs", "/openapi.json"]:
            assert client.get(path, headers=AUTH).status_code == 404


@pytest.mark.parametrize("state", ["unset", "missing", "unmigrated"])
def test_managed_entry_refuses_to_create_or_upgrade_a_database(tmp_path, monkeypatch, state):
    database = tmp_path / "private.sqlite3"
    if state == "unset":
        monkeypatch.delenv("HOME_DB_PATH", raising=False)
    else:
        monkeypatch.setenv("HOME_DB_PATH", str(database))
    if state == "unmigrated":
        database.touch()
    with pytest.raises(RuntimeError, match="HOME_DB_PATH") as error:
        create_managed_app()
    assert database.name not in str(error.value)
    if state == "unmigrated":
        assert database.stat().st_size == 0
    else:
        assert not database.exists()


def test_launch_agent_trusts_forwarded_https_only_from_loopback(identities):
    template = Path(__file__).parents[1] / "deploy/org.example.home-identity.plist"
    agent = plistlib.loads(template.read_bytes())
    assert set(agent["EnvironmentVariables"]) == {"HOME_DB_PATH"}
    command, *args = agent["ProgramArguments"]
    assert Path(command).name == "uvicorn"
    with uvicorn.main.make_context("uvicorn", args) as context:
        options = context.params
    assert options["env_file"] is None
    assert (options["host"], options["port"]) == ("127.0.0.1", 8788)
    assert not options["access_log"]
    assert options["factory"]
    assert options["forwarded_allow_ips"] == "127.0.0.1"
    config = uvicorn.Config(options["app"], factory=options["factory"], log_config=None,
                            proxy_headers=options["proxy_headers"], forwarded_allow_ips=options["forwarded_allow_ips"])
    config.load()
    headers = bearer(identities.local_admin())
    path = "/admin/v1/identity"
    for source, expected in [("127.0.0.1", 200), ("192.0.2.1", 403)]:
        with TestClient(config.loaded_app, client=(source, 12345)) as client:
            assert client.get(path, headers=headers).status_code == 403
            forwarded = {**headers, "X-Forwarded-Proto": "https"}
            assert client.get(path, headers=forwarded).status_code == expected
