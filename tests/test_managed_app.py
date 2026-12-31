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


def test_local_init_creates_private_managed_database_without_legacy_service(tmp_path, monkeypatch, capsys):
    import sqlite3
    import sys
    from contextlib import closing
    from home_service.admin import main

    path = tmp_path / "new.sqlite3"
    monkeypatch.setenv("HOME_DB_PATH", str(path))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    main(["init", str(path)])
    admin = capsys.readouterr().out.strip()
    assert not path.stat().st_mode & 0o077
    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        result = client.get("/admin/v1/identity", headers=bearer(admin))
        assert result.json()["role"] == "admin"
    with closing(sqlite3.connect(path)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not tables.intersection({"recordings", "link_submissions", "essays"})


def test_old_service_factory_and_legacy_write_routes_are_retired(identities):
    import importlib

    with TestClient(create_managed_app(), base_url="https://testserver") as client:
        device = identities.approve_device(identities.local_admin(), app="beer", targets=["work"])
        for headers in [AUTH, bearer(device)]:
            for path in ["/links", "/videos", "/recordings", "/essays", "/recordings/old/retry",
                         "/recordings/old/resummarize", "/recordings/old/stored", "/v1/links"]:
                assert client.post(path, headers=headers).status_code in (401, 404)
            assert client.delete("/recordings/old", headers=headers).status_code == 404
            assert client.get("/links/requests/old", headers=headers).status_code == 404
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("home_service.app")
