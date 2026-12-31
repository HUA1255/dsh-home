"""H10。只连临时 HTTPS 入口、模拟节点与发信服务。"""

import pytest
from .conftest import bearer
from .test_catalog import admin, beer, change, identities, managed
from .test_delivery import ack, approve, claim, content, listed, result
from .test_managed_transcription import prepare, submit, until, voice


def finished(client, admin, beer):
    run = submit(client, beer, prepare(client, admin, beer)).json()
    until(client, beer, run, lambda r: r["status"] == "succeeded")
    return run


def test_new_delivery_requires_admin_and_approved_recipient_and_never_exposes_original(
        voice, admin, beer, identities):
    voice.status = "succeeded"
    receiver = bearer(identities.approve_device(admin, app="beer", targets=["archive"]))
    wrong = bearer(identities.approve_device(admin, app="agent", targets=["archive"]))
    with managed() as client:
        run = finished(client, admin, beer)
        first = result(client, beer, run).json()
        assert approve(client, bearer(admin), run, receiver, target="archive").status_code == 403
        change(client, admin, "grant", 4, app="beer", target="archive")
        assert approve(client, bearer(admin), run, wrong, target="archive").status_code == 403
        assert approve(client, beer, run, receiver, target="archive").status_code == 403
        assert listed(client, receiver) == []
        new = approve(client, bearer(admin), run, receiver, target="archive")
        assert new.status_code == 200
        assert approve(client, bearer(admin), run, receiver, target="archive").json() == new.json()
        assert listed(client, receiver) == [new.json()]
        second = claim(client, receiver, new.json()).json()
        assert second["expires_at"] == first["expires_at"]
        assert result(client, receiver, run).status_code == 403
        for denied in (beer, bearer(admin), wrong):
            assert claim(client, denied, second).status_code == 403
            assert ack(client, denied, second).status_code == 403
            for item in second["artifacts"]:
                assert client.get("/v1/artifacts/" + item["id"] + "/content", headers=denied).status_code == 403
        assert content(first) != content(second)
        assert client.get(content(first), headers=receiver).status_code == 403
        assert client.get(content(second), headers=receiver).text == voice.exports["md"][1]
        assert ack(client, receiver, second).status_code == 200
        change(client, admin, "revoke", 5, app="beer", target="work")
        fresh = bearer(identities.approve_device(admin, app="beer", targets=["archive"]))
        assert approve(client, bearer(admin), run, fresh, target="archive").status_code == 403
        assert listed(client, beer)[0]["status"] == "pending"
        assert client.get(content(first), headers=beer).text == voice.exports["md"][1]
        device = client.get("/v1/identity", headers=receiver).json()["device_id"]
        assert client.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin)).status_code == 200
        assert claim(client, receiver, second).status_code == 401
        assert ack(client, receiver, second).status_code == 401
        assert client.get(content(second), headers=receiver).status_code == 401
        assert ack(client, beer, first).status_code == 200


def test_admin_can_trace_attempts_cancellation_receipts_and_expiry_without_private_inputs(
        voice, admin, beer, identities, monkeypatch, tmp_path):
    import time

    def report(client):
        response = client.get("/admin/v1/runs", headers=bearer(admin))
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert all(secret not in response.text for secret in ("hello", "scoped-token", "file-18", "job-42", admin))
        [entry] = response.json()["runs"]
        return entry

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    voice.status = "failed"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "failed")
        assert client.get("/admin/v1/runs", headers=beer).status_code == 403
        entry = report(client)
        assert entry["status"] == "failed" and entry["retryable"] and not entry["deliveries"]
        assert entry["run_id"] == run["run_id"] and entry["operation"] == "audio.transcribe"
        assert not listed(client, beer) and result(client, beer, run).status_code == 403
        now += 60
        voice.status = "succeeded"
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 202
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        entry = report(client)
        assert entry["attempt"] == 2 and entry["status"] == "succeeded"
        assert not entry.get("cancel_requested_at")
        [delivery] = entry["deliveries"]
        assert delivery["status"] == "pending"
        assert delivery["expires_at"] == now + 7 * 86400
        manifest = result(client, beer, run).json()
        assert ack(client, beer, manifest).status_code == 200
        assert report(client)["deliveries"][0]["status"] == "acknowledged"
    now += 7 * 86400
    with managed() as client:
        assert report(client)["deliveries"][0]["status"] == "acknowledged"
        assert (tmp_path / "home.sqlite3.inbox" / manifest["source"]["file_id"]).read_bytes() == b"original"


def test_management_shell_has_no_data_and_cancellation_is_visible(voice, admin, beer):
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
        assert client.post(run["status_url"] + "/cancel", headers=beer).status_code == 202
        [report] = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
        assert report["cancel_requested_at"] and report["reason"] == "remote_cancel_unavailable"
        assert not report["deliveries"] and not listed(client, beer)
        assert client.get("/admin/v1/runs").status_code == 401
        page = client.get("/manage/runs")
        assert page.status_code == 200 and run["run_id"] not in page.text
        assert "nonce-" in page.headers["content-security-policy"]
        assert page.headers["cache-control"] == "no-store"
        assert "/admin/v1/runs" in page.text and "取消待核对" in page.text and "待确认" in page.text
        assert client.get("http://testserver/manage/runs").status_code == 403


def mail_fixture(voice, monkeypatch, reply):
    import httpx

    requests = []
    monkeypatch.setenv("HOME_MANAGED_NOTIFY_ENABLED", "1")
    monkeypatch.setenv("HOME_NOTIFY_URL", "https://mail.example")
    monkeypatch.setenv("HOME_NOTIFY_TOKEN", "notify-only")

    async def respond(request):
        if request.url.host == "127.0.0.1":
            return await voice.respond(request)
        requests.append(request)
        return await reply(request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return requests


def notification(client, admin):
    import time

    end = time.monotonic() + 3
    while True:
        [entry] = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
        if entry["notification"] not in ("waiting", "pending", "sending"):
            return entry["notification"]
        assert time.monotonic() < end
        time.sleep(.03)


def test_failed_notification_survives_restart_without_rerunning_or_leaking_text(voice, admin, beer, monkeypatch):
    import httpx

    async def reject(request):
        return httpx.Response(403, text="private rejection")

    requests = mail_fixture(voice, monkeypatch, reject)
    voice.status = "succeeded"
    with managed() as client:
        run = finished(client, admin, beer)
        assert notification(client, admin) == "failed"
        assert "private rejection" not in client.get("/admin/v1/runs", headers=bearer(admin)).text
        manifest = result(client, beer, run).json()
        assert ack(client, beer, manifest).status_code == 200
    with managed() as client:
        assert notification(client, admin) == "failed"
        assert ack(client, beer, manifest).status_code == 200
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 409
        assert voice.calls.count("/v1/jobs") == voice.calls.count("/v1/files") == 1
    [request] = requests
    assert request.url == "https://mail.example/notifications" and request.method == "POST"
    assert request.headers["authorization"] == "Bearer notify-only"
    for value in (run["run_id"], "hello", "file-18", "job-42", "work", "beer"):
        assert value.encode() not in request.content


@pytest.mark.parametrize("mode", ["off", "admin", "device", "legacy", "http", "missing", "untrusted_url",
                                  "revoked", "drain", "regranted", "ok"])
def test_only_enabled_separate_verified_destination_and_authorized_device_may_notify(
        voice, admin, beer, monkeypatch, mode):
    import httpx

    async def accept(request):
        return httpx.Response(201, json={"status": "pending"})

    requests = mail_fixture(voice, monkeypatch, accept)
    if mode == "off":
        monkeypatch.delenv("HOME_MANAGED_NOTIFY_ENABLED")
    elif mode in ("admin", "device", "missing"):
        token = {"admin": admin, "device": beer["Authorization"].split()[1], "missing": ""}
        monkeypatch.setenv("HOME_NOTIFY_TOKEN", token[mode])
    elif mode == "legacy":
        monkeypatch.setenv("HOME_ACCESS_KEY", "notify-only")
    elif mode == "http":
        monkeypatch.setenv("HOME_NOTIFY_URL", "http://mail.example")
    elif mode == "untrusted_url":
        monkeypatch.setenv("HOME_NOTIFY_URL", "https://user@mail.example")
    voice.status = "succeeded"
    with managed() as client:
        if mode in ("revoked", "drain", "regranted"):
            voice.block = "/v1/jobs/job-42"
            run = submit(client, beer, prepare(client, admin, beer)).json()
            until(client, beer, run, lambda _: voice.block in voice.calls)
            if mode == "revoked":
                device = client.get("/v1/identity", headers=beer).json()["device_id"]
                assert client.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin)).status_code == 200
            elif mode == "drain":
                change(client, admin, "drain", 4)
            else:
                change(client, admin, "revoke", 4, app="beer", target="work")
                change(client, admin, "grant", 5, app="beer", target="work")
            voice.block = None
        else:
            run = finished(client, admin, beer)
        assert notification(client, admin) == {"ok": "accepted", "off": "disabled"}.get(mode, "blocked")
        if mode != "revoked":
            assert result(client, beer, run).status_code == 200
        assert len(requests) == (1 if mode == "ok" else 0)
        assert voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("targets", [
    "", "[", "null", "[]", '"work-extra"', '{"work": false}', '["work", 1]', '["work-extra"]',
])
def test_invalid_device_grant_blocks_notification_without_aborting_delivery(
        voice, admin, beer, identities, monkeypatch, targets):
    async def no_mail(request):
        raise AssertionError("授权读取失败不可外发")

    requests = mail_fixture(voice, monkeypatch, no_mail)
    voice.status = "succeeded"
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
        # 临时库模拟已受理后，设备目标授权记录损坏。
        with identities.transaction() as db:
            db.execute("UPDATE home_devices SET targets=?", (targets,))
        voice.block = None
        assert notification(client, admin) == "blocked"
        assert not requests
        with identities.transaction() as db:
            db.execute("""UPDATE home_devices SET targets='["work"]'""")
        assert result(client, beer, run).status_code == 200


@pytest.mark.parametrize("lost", ["timeout", "shutdown", "unexpected"])
def test_uncertain_mail_is_not_sent_twice(voice, admin, beer, monkeypatch, lost):
    import asyncio
    import httpx

    async def lose(request):
        if lost == "shutdown":
            await asyncio.Event().wait()
        if lost == "unexpected":
            raise RuntimeError("synthetic transport failure")
        raise httpx.ReadTimeout("synthetic")

    requests = mail_fixture(voice, monkeypatch, lose)
    voice.status = "succeeded"
    with managed() as client:
        run = finished(client, admin, beer)
        until(client, beer, run, lambda _: bool(requests))
        if lost != "shutdown":
            assert notification(client, admin) == "unknown"
    with managed() as client:
        assert notification(client, admin) == "unknown"
        assert result(client, beer, run).status_code == 200
    assert len(requests) == voice.calls.count("/v1/jobs") == 1


def test_upgrade_recovers_h06_success_without_extending_deadline_or_resending(voice, admin, beer, identities,
                                                                           monkeypatch):
    import time
    from datetime import datetime

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    voice.status = "succeeded"
    with managed() as client:
        run = finished(client, admin, beer)

    # 临时库只保留 H06 成功时的原始行，模拟 H07 尚未登记转写交付的升级输入。
    with identities.transaction() as db:
        db.execute("DELETE FROM home_resource_owners WHERE kind='artifact'")
        db.execute("DELETE FROM home_original_deliveries")
        db.execute("DROP TABLE home_delivery_parts")
        db.execute("DROP TABLE home_run_notifications")
    now += 300

    async def no_mail(request):
        raise AssertionError("升级不能向旧任务补发通知")

    requests = mail_fixture(voice, monkeypatch, no_mail)
    with managed() as client:
        [item] = listed(client, beer)
        manifest = claim(client, beer, item).json()
        assert manifest == result(client, beer, run).json()
        assert datetime.fromisoformat(manifest["expires_at"]).timestamp() == now - 300 + 7 * 86400
        assert client.get(content(manifest), headers=beer).text == voice.exports["md"][1]
        assert notification(client, admin) == "disabled"
        assert not requests and voice.calls.count("/v1/jobs") == 1


def test_expiry_without_polling_does_not_delete_only_copy(voice, admin, monkeypatch, tmp_path):
    import time
    from .test_pairing import approved, exchange

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    voice.status = "succeeded"
    with managed() as client:
        pair = exchange(client, approved(client, bearer(admin))).json()
        owner = bearer(pair["session"])
        run = finished(client, admin, owner)
        manifest = result(client, owner, run).json()
    now += 7 * 86400
    with managed() as client:
        [record] = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
        assert record["deliveries"][0]["status"] == "expired"
        token = client.post("/v1/sessions/refresh", headers=bearer(pair["refresh"])).json()
        owner = bearer(token["session"])
        assert listed(client, owner)[0]["status"] == "expired"
        assert ack(client, owner, manifest).status_code == 410
        assert result(client, owner, run).status_code == 410
        assert client.get(content(manifest), headers=owner).status_code == 410
        assert (tmp_path / "home.sqlite3.inbox" / manifest["source"]["file_id"]).read_bytes() == b"original"


def test_unapproved_inbox_grant_cannot_relabel_failed_transcription(voice, admin, beer, identities):
    from .test_inbox import change as grant_inbox

    voice.status = "failed"
    receiver = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "failed")
        assert grant_inbox(client, admin).status_code == 200
        assert listed(client, beer) == []
        assert result(client, beer, run).status_code == 403
        assert approve(client, bearer(admin), run, receiver, target="work").status_code == 403
