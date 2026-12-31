"""托管 HTTPS 入口和隔离的 WebDAV、语音、内容服务。"""

import hashlib
import json
import socket
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from .conftest import bearer
from .test_catalog import admin, approve_voice, beer, change, identities, managed
from .test_inbox import change as grant_inbox, intent as store, confirm, lookup, offers, submit, upload
from .test_managed_transcription import until, voice
from .test_minutes import brew, grant, setup_nodes

NAS = {"material": "audio", "destination": "家庭 NAS（录音原件）"}


@pytest.fixture
def nas_contract():
    sample = Path(__file__).parents[1] / "contracts/v1/nas.json"
    return json.loads(sample.read_text(encoding="utf-8"))


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("HOME_WEBDAV_URL", "http://127.0.0.1:31417/dav")
    monkeypatch.setenv("HOME_WEBDAV_USER", "example-user")
    monkeypatch.setenv("HOME_WEBDAV_PASSWORD", "example-password")
    monkeypatch.setenv("HOME_WEBDAV_ROOT", "archive")


def test_recording_plans_bind_archive_but_model_grants_survive_storage_change(
        configured, brew, admin, beer, monkeypatch, nas_contract):
    with managed() as client:
        form = setup_nodes(client, admin, beer)
        grant(client, admin)
        audio, minutes = offers(client, beer)
        prior = []
        for op in (audio, minutes):
            example = nas_contract[op["id"]]
            assert op["data_use"] == example["data_use"]
            assert op["data_use"][-1] == NAS
            assert "example-password" not in str(op)
            form.update(operation=op["id"], offer_revision=op["offer_revision"])
            plan = client.post("/v1/plans", headers=beer, json=form).json()
            assert plan["disclosures"] == example["disclosures"] == op["data_use"]
            assert confirm(client, beer, plan).status_code == 200
            prior.append(plan)
    monkeypatch.setenv("HOME_WEBDAV_ROOT", "new-archive")
    with managed() as client:
        assert [op["id"] for op in offers(client, beer)] == ["audio.transcribe", "meeting.minutes"]
        for plan in prior:
            assert upload(client, beer, plan).json()["code"] == "OFFER_CHANGED"


@pytest.mark.parametrize("missing", ["", "admin"])
def test_incomplete_config_or_reused_credentials_hide_new_recordings(
        configured, voice, admin, beer, monkeypatch, missing):
    monkeypatch.setenv("HOME_WEBDAV_PASSWORD", admin if missing else "")
    with managed() as client:
        approve_voice(client, admin)
        assert offers(client, beer) == []


@pytest.fixture
def dav(configured, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, data=b""):
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_MKCOL(self):
            self.reply(405 if self.path == "/dav/archive/" else 201)

        def do_PUT(self):
            if self.headers.get("If-None-Match") != "*" or self.path in self.server.files:
                return self.reply(412)
            self.server.files[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            if getattr(self.server, "drop_put", False):
                self.close_connection = True
                return
            self.reply(201)

        def do_MOVE(self):
            dest = urlsplit(self.headers["Destination"]).path
            if getattr(self.server, "race", False):
                self.server.files[dest] = b"unrelated"
            if self.headers.get("Overwrite") != "F" or dest in self.server.files:
                return self.reply(412)
            self.server.files[dest] = self.server.files.pop(self.path)
            if getattr(self.server, "drop_move", False):
                self.close_connection = True
                return
            self.reply(201)

        def do_GET(self):
            if self.path not in self.server.files:
                return self.reply(404)
            if self.path.endswith(".part") and getattr(self.server, "pause", None):
                self.server.pause()
            self.reply(200, getattr(self.server, "corrupt", self.server.files[self.path]))

        def parse_request(self):
            if not super().parse_request():
                return False
            self.server.requests.append((self.command, self.path))
            if getattr(self.server, "redirect", False):
                self.send_response(307)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
                return False
            return True

        def log_request(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.files, server.requests = {}, []
        thread = Thread(target=server.serve_forever, args=(.01,))
        thread.start()
        monkeypatch.setenv("HOME_WEBDAV_URL", f"http://127.0.0.1:{server.server_port}/dav")
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def approved(client, admin, beer, minutes=False):
    form = setup_nodes(client, admin, beer)
    if minutes:
        grant(client, admin)
        form.update(operation="meeting.minutes", offer_revision=offers(client, beer)[1]["offer_revision"])
    plan = client.post("/v1/plans", headers=beer, json=form).json()
    assert confirm(client, beer, plan).status_code == 200
    return plan, form | {"plan_id": plan["plan_id"], "request_id": "run-1"}


@pytest.mark.parametrize("minutes", [False, True])
def test_verified_recordings_are_archived_once_before_dispatch(
        minutes, dav, brew, voice, admin, beer, tmp_path, caplog):
    caplog.set_level("INFO")
    voice.status = "succeeded"
    with managed() as client:
        plan, form = approved(client, admin, beer, minutes)
        path = f"/dav/archive/managed-v1/{plan['plan_id']}.wav"
        assert upload(client, beer, plan, content=b"tampered").status_code == 422
        assert not dav.requests
        saved = upload(client, beer, plan)
        assert saved.status_code == 201
        assert dav.files == {path: b"original"}
        assert dav.requests[-1] == ("GET", path)
        assert "/v1/files" not in voice.calls
        assert upload(client, beer, plan).json() == saved.json()
        assert upload(client, beer, plan, content=b"tampered").status_code == 409
        assert [cmd for cmd, _ in dav.requests].count("PUT") == 1
        form["input"] = saved.json()
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda result: result["status"] == "succeeded")
        assert submit(client, beer, form).json()["run_id"] == run["run_id"]
        assert voice.calls.count("/v1/jobs") == 1
        assert len(brew["writes"]) == int(minutes)
        assert (tmp_path / "home.sqlite3.inbox" / saved.json()["file_id"]).read_bytes() == b"original"
        assert not any(x in caplog.text for x in ("example-user", "example-password", "/dav/"))


@pytest.mark.parametrize("method", ["drop_put", "drop_move"])
def test_lost_response_retains_local_and_recovers_same_request_after_restart(
        method, dav, brew, voice, admin, beer, tmp_path, nas_contract):
    setattr(dav, method, True)
    with managed() as client:
        plan, form = approved(client, admin, beer)
        result = upload(client, beer, plan)
        failure = nas_contract["upload_failure"]
        assert result.status_code == failure["status"] == 503
        assert result.json() == failure["body"] == {"code": "ARCHIVE_UNAVAILABLE", "retryable": True}
        assert lookup(client, beer) == []
        [local] = (tmp_path / "home.sqlite3.inbox").iterdir()
        assert local.read_bytes() == b"original"
        assert submit(client, beer, form, input={"file_id": local.name}).status_code == 409
        assert "/v1/files" not in voice.calls
    with managed() as client:
        assert lookup(client, beer) == []
        assert upload(client, beer, plan, content=b"tampered").status_code == 409
        assert upload(client, beer, plan, request_id="different").status_code == 409
        assert upload(client, beer, plan).json() == {"file_id": local.name}
        assert lookup(client, beer) == [{"file_id": local.name}]
        assert [cmd for cmd, _ in dav.requests].count("PUT") == 1


@pytest.mark.parametrize("corrupt", [b"tampered", b"short", b"too long!"])
def test_failed_readback_never_publishes_or_starts_work(dav, brew, voice, admin, beer, corrupt):
    dav.corrupt = corrupt
    with managed() as client:
        plan, form = approved(client, admin, beer, minutes=True)
        assert upload(client, beer, plan).status_code == 503
        assert lookup(client, beer) == []
        assert not any(cmd == "MOVE" for cmd, _ in dav.requests)
        assert "/v1/files" not in voice.calls and not brew["writes"]
        del dav.corrupt
        assert upload(client, beer, plan).status_code == 201
        assert len(dav.files) == 1


def test_foreign_file_appears_during_move_and_is_never_replaced(dav, brew, admin, beer):
    dav.race = True
    with managed() as client:
        plan, form = approved(client, admin, beer)
        for _ in range(2):
            assert upload(client, beer, plan).status_code == 503
            assert lookup(client, beer) == []
            assert dav.files[f"/dav/archive/managed-v1/{plan['plan_id']}.wav"] == b"unrelated"
        assert [cmd for cmd, _ in dav.requests].count("MOVE") == 1


def test_revoke_during_readback_prevents_publish_and_dispatch(dav, brew, voice, admin, beer):
    with managed() as client:
        plan, form = approved(client, admin, beer)
        dav.pause = lambda: change(client, admin, "pause", 4)
        assert upload(client, beer, plan).json()["code"] == "OFFER_CHANGED"
        assert lookup(client, beer) == []
        assert not any(cmd == "MOVE" for cmd, _ in dav.requests)
        assert "/v1/files" not in voice.calls


def test_inbox_store_remains_local_only(dav, identities, admin, beer):
    with managed() as client:
        assert grant_inbox(client, admin).status_code == 200
        [offer] = offers(client, beer)
        plan = client.post("/v1/plans", headers=beer, json=store(offer)).json()
        assert NAS not in plan["disclosures"]
        assert confirm(client, beer, plan).status_code == 200
        assert upload(client, beer, plan).status_code == 201
        assert not dav.requests


@pytest.mark.parametrize("fault", ["redirect", "timeout"])
def test_untrusted_response_or_timeout_never_downgrades_to_local(
        fault, dav, brew, admin, beer, monkeypatch, caplog):
    with managed() as client:
        plan, _ = approved(client, admin, beer)
        with monkeypatch.context() as error:
            if fault == "redirect":
                error.setattr(dav, "redirect", True, raising=False)
            else:
                connect = socket.socket.connect

                def timeout(sock, address):
                    if address == dav.server_address:
                        raise TimeoutError("private-details")
                    return connect(sock, address)

                error.setattr(socket.socket, "connect", timeout)
            result = upload(client, beer, plan)
            assert result.status_code == 503
            assert "private-details" not in result.text + caplog.text
            assert all(path != "/elsewhere" for _, path in dav.requests)
            assert lookup(client, beer) == []
        assert upload(client, beer, plan).status_code == 201


def test_migrating_local_uploads_preserves_receipts_and_never_backfills_without_consent(
        brew, voice, admin, beer, tmp_path, monkeypatch):
    voice.status = "succeeded"
    for name in ("URL", "USER", "PASSWORD", "ROOT"):
        monkeypatch.delenv("HOME_WEBDAV_" + name, raising=False)
    with managed() as client:
        plan, form = approved(client, admin, beer)
        form["input"] = upload(client, beer, plan).json()
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda result: result["status"] == "succeeded")
    # 模拟升级前的数据库，包含已受理的本地录音。
    db = sqlite3.connect(tmp_path / "home.sqlite3")
    db.execute("ALTER TABLE home_inbox_plans DROP COLUMN archive_state")
    db.close()
    monkeypatch.setenv("HOME_WEBDAV_URL", "http://127.0.0.1:1/dav")
    monkeypatch.setenv("HOME_WEBDAV_USER", "example-user")
    monkeypatch.setenv("HOME_WEBDAV_PASSWORD", "example-password")
    with managed() as client:
        assert lookup(client, beer) == [form["input"]]
        assert submit(client, beer, form).json()["run_id"] == run["run_id"]
        assert upload(client, beer, plan).json()["code"] == "OFFER_CHANGED"
        assert voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize(("interrupted", "content"), [
    ("writing", b"orig"), ("writing", b"tampered"), ("writing", b"original"),
    ("archiving", b"original"),
])
def test_startup_recovers_interrupted_upload_without_automatic_write(
        dav, brew, admin, beer, tmp_path, interrupted, content):
    with managed() as client:
        plan, _ = approved(client, admin, beer)
    # 模拟进程被中止时磁盘上仅有在途记录及其本地文件。
    file_id = "a" * 32
    path = tmp_path / "home.sqlite3.inbox" / file_id
    path.write_bytes(content)
    db = sqlite3.connect(tmp_path / "home.sqlite3")
    db.execute("""UPDATE home_inbox_plans SET upload_id='up-1', file_id=?, archive_state=?
                WHERE plan_id=?""", (file_id, interrupted, plan["plan_id"]))
    db.commit()
    db.close()
    with managed() as client:
        assert lookup(client, beer) == []
        assert not dav.requests
        if content == b"original":
            assert path.read_bytes() == content
        else:
            assert not path.exists()
        result = upload(client, beer, plan)
        assert result.status_code == 201
        if content == b"original":
            assert result.json() == {"file_id": file_id}
        assert list(dav.files.values()) == [b"original"]


def recorded(client, admin, beer):
    plan, form = approved(client, admin, beer)
    form["input"] = upload(client, beer, plan).json()
    run = submit(client, beer, form).json()
    until(client, beer, run, lambda result: result["status"] == "succeeded")
    return plan, run["run_id"], form["input"]["file_id"]


def test_submitting_device_can_play_the_original_by_run_with_ranges(dav, brew, voice, admin, beer, identities):
    voice.status = "succeeded"
    with managed() as client:
        plan, run, _ = recorded(client, admin, beer)
        path = f"/v1/runs/{run}/original"
        whole = client.get(path, headers=beer)
        assert whole.status_code == 200 and whole.content == b"original"
        assert whole.headers["content-type"] == "audio/wav" and whole.headers["accept-ranges"] == "bytes"
        assert whole.headers["x-content-sha256"] == hashlib.sha256(b"original").hexdigest()
        for asked, status, body, shown in [("bytes=0-", 206, b"original", "bytes 0-7/8"),
                                           ("bytes=2-4", 206, b"igi", "bytes 2-4/8"), ("bytes=-3", 206, b"nal", "bytes 5-7/8"),
                                           ("bytes=6-99", 206, b"al", "bytes 6-7/8"), ("bytes=4-2", 200, b"original", None),
                                           ("bytes=0-1,3-4", 200, b"original", None)]:
            part = client.get(path, headers=beer | {"range": asked})
            assert (part.status_code, part.content, part.headers.get("content-range")) == (status, body, shown)
            assert part.headers["content-length"] == str(len(body))
        for asked in ("bytes=8-", "bytes=-0"):
            beyond = client.get(path, headers=beer | {"range": asked})
            assert beyond.status_code == 416 and beyond.headers["content-range"] == "bytes */8"
        other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
        assert client.get(path, headers=other).status_code == 403
        assert client.get(path + "?x=1", headers=beer).status_code == 400
        [item] = client.get("/v1/deliveries?target=work", headers=beer).json()["deliveries"]
        manifest = client.get(f"/v1/deliveries/{item['delivery_id']}/result", headers=beer).json()
        assert manifest["archive"] == {"path": f"managed-v1/{plan['plan_id']}.wav"}
        assert "/dav" not in str(manifest)
        device = client.get("/v1/identity", headers=beer).json()["device_id"]
        client.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin))
        assert client.get(path, headers=beer).status_code == 401


def test_removed_original_falls_back_to_the_verified_archive_and_explains_failures(
        dav, brew, voice, admin, beer, tmp_path):
    voice.status = "succeeded"
    with managed() as client:
        plan, run, file_id = recorded(client, admin, beer)
        path = f"/v1/runs/{run}/original"
        local = tmp_path / "home.sqlite3.inbox" / file_id
        local.write_bytes(b"replaced")
        assert client.get(path, headers=beer).json()["code"] == "FILE_CHANGED"
        local.unlink()
        dav.requests.clear()
        dav.corrupt = b"tampered"
        assert client.get(path, headers=beer | {"range": "bytes=0-1"}).json()["code"] == "FILE_CHANGED"
        dav.corrupt = b"original"
        dav.requests.clear()
        for asked, body in [("bytes=0-1", b"or"), ("bytes=5-", b"nal"), ("bytes=2-3", b"ig")]:
            assert client.get(path, headers=beer | {"range": asked}).content == body
        # 拖动不重新下载归档。
        assert len(dav.requests) == 1
    dav.files.clear()
    with managed() as client:
        missing = client.get(path, headers=beer)
        assert missing.status_code == 404 and missing.json()["code"] == "ORIGINAL_MISSING"
        dav.redirect = True
        down = client.get(path, headers=beer)
        assert down.status_code == 503 and down.json() == {"code": "ARCHIVE_UNAVAILABLE", "retryable": True}
