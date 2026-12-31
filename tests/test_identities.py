"""H02：请求正文和路径里的编号都不能代替服务端身份。"""

import sys
import time
from dataclasses import replace

import pytest

from home_service.admin import main
from home_service.identity import IdentityStore
from home_service.store import Store

from .conftest import AUTH, bearer


@pytest.mark.parametrize("method,path", [
    ("GET", "/admin/v1/identity"),
    ("POST", "/admin/v1/pairings/p1/approve"),
    ("GET", "/v1/identity"),
])
def test_legacy_key_cannot_use_managed_routes(client, method, path):
    response = client.request(method, "https://testserver" + path, headers=AUTH, json={"role": "admin"})
    assert response.status_code == 403
    assert response.json() == {"code": "FORBIDDEN", "retryable": False}


def test_first_admin_is_local_only_and_survives_restart(settings, start):
    with start() as client:
        path = "https://testserver/admin/v1/identity"
        assert client.post("/admin/v1/bootstrap").status_code == 401
        identities = IdentityStore(settings.db_path)
        token = identities.local_admin()
        with pytest.raises(ValueError):
            identities.local_admin()
        reply = client.get(path, headers=bearer(token))
        assert reply.status_code == 200
        assert reply.json() == {"home_id": identities.home_id, "role": "admin"}
        assert client.get("/recordings", headers=bearer(token)).status_code == 401
        assert client.get("https://testserver/v1/identity", headers=bearer(token)).status_code == 403
    with start() as client:
        assert client.get(path, headers=bearer(token)).json() == reply.json()


def test_managed_transport_and_unambiguous_bearer(client, settings):
    token = IdentityStore(settings.db_path).local_admin()
    path = "/admin/v1/identity"
    assert client.get(path, headers=bearer(token)).status_code == 403
    both = list(AUTH.items()) + list(bearer(token).items())
    assert client.get("https://testserver" + path, headers=both).status_code == 401
    assert client.get("/recordings", headers=both).status_code == 401


def test_only_local_terminal_can_initialize_or_replace_admin(client, settings, monkeypatch, capsys):
    path = "https://testserver/admin/v1/identity"
    initialize = ["init", str(settings.db_path)]
    with pytest.raises(SystemExit):
        main(initialize)
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    main(initialize)
    original = capsys.readouterr().out.strip()
    assert client.get(path, headers=bearer(original)).status_code == 200
    main(["rotate", str(settings.db_path)])
    replacement = capsys.readouterr().out.strip()
    assert client.get(path, headers=bearer(original)).status_code == 401
    assert client.get(path, headers=bearer(replacement)).status_code == 200


def test_only_admin_can_bind_device_app_and_targets(client, settings):
    identities = IdentityStore(settings.db_path)
    admin = identities.local_admin()
    session = identities.approve_device(admin, app="beer", targets=["work"])
    for unauthorized in ["", settings.access_key, session]:
        with pytest.raises(PermissionError):
            identities.approve_device(unauthorized, app="other", targets=["archive"])
    response = client.get("https://testserver/v1/identity?app=other&target=archive", headers=bearer(session))
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    assert response.json() == {
        "home_id": identities.home_id, "role": "device", "device_id": identities.authenticate(session).device_id,
        "app": "beer", "targets": ["work"],
    }
    assert client.get("https://testserver/admin/v1/identity", headers=bearer(session)).status_code == 403
    assert client.post("https://testserver/admin/v1/pairings/p1/approve", headers=bearer(session)).status_code == 403


@pytest.mark.parametrize("targets", [
    "", "[", "null", '"work"', '{"work": true}', '["work", 1]', '["work", " "]', b'["work"]',
])
def test_invalid_stored_targets_reject_device_session(client, settings, targets):
    store = IdentityStore(settings.db_path)
    session = store.approve_device(store.local_admin(), app="beer", targets=["work"])
    with store.transaction() as db:
        db.execute("UPDATE home_devices SET targets=?", (targets,))
    response = client.get("https://testserver/v1/identity", headers=bearer(session))
    assert response.status_code == 401


def test_explicit_empty_target_list_keeps_device_identity_without_grants(client, settings):
    store = IdentityStore(settings.db_path)
    session = store.approve_device(store.local_admin(), app="beer", targets=[])
    response = client.get("https://testserver/v1/identity", headers=bearer(session))
    assert response.status_code == 200 and response.json()["targets"] == []


@pytest.mark.parametrize("kind", ["run", "artifact"])
def test_task_and_file_are_private_even_for_same_app_and_inbox(client, settings, kind):
    store = IdentityStore(settings.db_path)
    admin = store.local_admin()
    first = store.authenticate(store.approve_device(admin, app="beer", targets=["work"]))
    second = store.authenticate(store.approve_device(admin, app="beer", targets=["work"]))
    other = store.authenticate(store.approve_device(admin, app="other", targets=["work"]))
    store.bind(first, kind, "one", target="work")
    store.bind(second, kind, "two", target="work")
    with pytest.raises(PermissionError):
        store.bind(second, kind, "one", target="work")
    with pytest.raises(PermissionError):
        store.bind(first, kind, "three", target="archive")
    reopened = IdentityStore(settings.db_path)
    assert reopened.can_access(first, kind, "one", target="work")
    assert reopened.can_access(second, kind, "two", target="work")
    assert not reopened.can_access(first, kind, "one", target="archive")
    assert not reopened.can_access(first, kind, "two", target="work")
    for foreign in [second, other, store.authenticate(admin)]:
        assert not reopened.can_access(foreign, kind, "one", target="work")


def test_admin_refuses_unrelated_databases(tmp_path, capsys, monkeypatch):
    other = tmp_path / "other.sqlite3"
    other.touch()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    with pytest.raises(SystemExit):
        main(["init", str(other)])
    assert not capsys.readouterr().out
    assert other.stat().st_size == 0


def test_migration_preserves_legacy_tasks_and_file_without_device_access(settings, start):
    old = Store(settings.db_path)
    original = settings.originals_dir / "old" / "old.wav"
    original.parent.mkdir()
    original.write_bytes(b"original")
    old.create("old", original.name, original)
    old.set_step("old", "summarize", "done", transcript_md="legacy transcript")
    old.close()

    for boot in range(2):
        with start() as client:
            store = IdentityStore(settings.db_path)
            if boot == 0:
                session = store.approve_device(store.local_admin(), app="beer", targets=["work"])
            assert client.get("/recordings/old/transcript", headers=AUTH).json()["markdown"] == "legacy transcript"
            assert client.get("/recordings/old/audio", headers=AUTH).content == b"original"
            assert client.get("https://testserver/v1/identity", headers=bearer(session)).status_code == 200
            for path in ["/recordings", "/recordings/old", "/recordings/old/audio", "/links/requests/x", "/essays/x"]:
                assert client.get(path, headers=bearer(session)).status_code == 401


def test_expired_device_cannot_read_or_bind_even_with_a_cached_identity(client, settings, monkeypatch):
    store = IdentityStore(settings.db_path)
    session = store.approve_device(store.local_admin(), app="beer", targets=["work"])
    device = store.authenticate(session)
    store.bind(device, "artifact", "file", target="work")
    later = time.time() + 15 * 60
    monkeypatch.setattr(time, "time", lambda: later)
    assert client.get("https://testserver/v1/identity", headers=bearer(session)).status_code == 401
    assert not store.can_access(device, "artifact", "file", target="work")
    with pytest.raises(PermissionError):
        store.bind(device, "run", "task", target="work")


@pytest.mark.parametrize("app, targets", [("", ["work"]), ("beer", [" "]), ("beer", "work")])
def test_ambiguous_device_grants_are_rejected(client, settings, app, targets):
    store = IdentityStore(settings.db_path)
    with pytest.raises(ValueError):
        store.approve_device(store.local_admin(), app=app, targets=targets)


def test_session_cannot_be_reassigned_by_substituting_device_or_target(client, settings):
    store = IdentityStore(settings.db_path)
    admin = store.local_admin()
    first = store.authenticate(store.approve_device(admin, app="beer", targets=["work"]))
    second = store.authenticate(store.approve_device(admin, app="beer", targets=["work"]))
    store.bind(first, "run", "one", target="work")
    forged = replace(second, device_id=first.device_id)
    assert not store.can_access(forged, "run", "one", target="work")
    with pytest.raises(PermissionError):
        store.bind(replace(first, targets=("secret",)), "run", "two", target="secret")
