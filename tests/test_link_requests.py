"""链接提交的请求编号：重放、并发、丢响应、重启、删除后核对同一个任务。"""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from home_service.identity import IdentityStore
from home_service.pipeline import Pipeline
from home_service.store import Store

from .conftest import AUTH, settled, wait_for
from .test_links import SHARE_LINK, ZVIDEO, client, ready, submit  # noqa: F401 - pytest 夹具
from .test_summary import fake_brew, make_old_db, start_home, summary_settings  # noqa: F401 - pytest 夹具

RID = "beer_01-AbC"
BAD_IDS = ["", "a b", "编号", "a/b", "a.b", "abc\n", "x" * 129]


def post(c, url=ZVIDEO, path="/links", **extra):
    return c.post(path, headers=AUTH, json={"url": url, **extra})


def lookup(c, request_id=RID):
    return c.get(f"/links/requests/{request_id}", headers=AUTH)


def recordings(c):
    return c.get("/recordings", headers=AUTH).json()["recordings"]


def assert_error(r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["error_code"] == code
    assert r.json()["detail"]


# ---- 受理与重放 ----


@pytest.mark.parametrize("path", ["/links", "/videos"])
def test_replay_returns_the_same_task(client, fake_beebox, path):  # noqa: F811
    first = post(client, path=path, request_id=RID)
    assert first.status_code == 201
    created = first.json()
    assert created["request_id"] == RID and created["source_url"] == ZVIDEO
    done = wait_for(client, created["id"], ready)

    # 去掉首尾空白、补上默认 prefer 之后参数相同
    for extra in ({}, {"prefer": None}, {"prefer": "asr"}):
        again = post(client, url=f"  {ZVIDEO}\n", path=path, request_id=RID, **extra)
        assert again.status_code == 200
        assert again.json() == done | {"request_id": RID}  # 当前视图，不是受理时的
    assert len(recordings(client)) == 1
    assert len(fake_beebox.sources) == 1


def test_alias_shares_legacy_request_ids_even_with_client_scope_fields(client):  # noqa: F811
    headers = {**AUTH, "X-Device-Id": "d1", "X-App": "beer", "X-Protocol": "v1"}
    body = {"url": ZVIDEO, "request_id": RID, "device_id": "d1", "app": "beer", "protocol": "v1", "caller": "d1"}
    first = client.post("/videos", headers=headers, json=body)
    assert first.status_code == 201
    again = post(client, path="/links", request_id=RID)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]
    assert lookup(client).json()["id"] == first.json()["id"]
    assert_error(client.post("/links", headers=headers, json={**body, "prefer": "platform"}),
                 409, "REQUEST_CONFLICT")


def test_replay_does_not_restart_a_failed_task(client, fake_beebox):  # noqa: F811
    fake_beebox.script = ["queued", "failed"]
    fake_beebox.fail_code = "SPEECH_ENGINE_FAILED"
    rec_id = post(client, request_id=RID).json()["id"]
    wait_for(client, rec_id, settled)
    again = post(client, request_id=RID)
    assert again.status_code == 200 and again.json()["status"] == "failed"
    assert len(fake_beebox.sources) == 1


@pytest.mark.parametrize("change", [{"url": "https://youtu.be/dQw4w9WgXcQ"}, {"prefer": "platform"},
                                    {"url": "https://example.com/not-in-list"}])
def test_same_id_with_other_parameters_conflicts(client, change):  # noqa: F811
    post(client, request_id=RID)
    assert_error(post(client, **{"request_id": RID, **change}), 409, "REQUEST_CONFLICT")
    assert len(recordings(client)) == 1


def test_new_id_for_the_same_url_creates_a_new_task(client):  # noqa: F811
    a, b = post(client, request_id="req-1"), post(client, request_id="req-2")
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]
    assert len(recordings(client)) == 2


def test_without_request_id_every_submit_creates(client):  # noqa: F811
    a, b = submit(client, ZVIDEO), submit(client, ZVIDEO)
    assert a["id"] != b["id"]
    assert "request_id" not in a


@pytest.mark.parametrize("bad", [*BAD_IDS, None, 123, ["a"]])
def test_invalid_request_id_is_rejected(client, bad):  # noqa: F811
    assert_error(post(client, request_id=bad), 400, "INVALID_REQUEST_ID")
    assert recordings(client) == []


def test_longest_request_id_is_accepted(client):  # noqa: F811
    assert post(client, request_id="x" * 128).status_code == 201
    assert lookup(client, "x" * 128).status_code == 200


@pytest.mark.parametrize("body, code", [({"url": " "}, "INVALID_URL"), ({"url": "https://example.com"}, "UNSUPPORTED_URL"),
                                        ({"url": ZVIDEO, "prefer": "x"}, "INVALID_PREFER")])
def test_rejected_submit_does_not_use_up_the_id(client, body, code):  # noqa: F811
    assert_error(client.post("/links", headers=AUTH, json={**body, "request_id": RID}), 400, code)
    assert_error(lookup(client), 404, "REQUEST_NOT_FOUND")
    assert post(client, request_id=RID).status_code == 201


# ---- 按编号查询 ----


def test_lookup_returns_the_task(client):  # noqa: F811
    created = post(client, request_id=RID).json()
    done = wait_for(client, created["id"], ready)
    r = lookup(client)
    assert r.status_code == 200
    assert r.json() == done | {"request_id": RID}


def test_lookup_unknown_id(client):  # noqa: F811
    assert_error(lookup(client), 404, "REQUEST_NOT_FOUND")


@pytest.mark.parametrize("bad", ["", "a%20b", "a.b", "a/b", "a%2Fb", "abc%0A", "a%0Ab", "x" * 129])
def test_lookup_invalid_id(client, bad):  # noqa: F811
    assert_error(lookup(client, bad), 400, "INVALID_REQUEST_ID")


def test_lookup_needs_access_key(client):  # noqa: F811
    assert client.get(f"/links/requests/{RID}").status_code == 401


# ---- 请求编号只在原协议和已认证的调用者内有效 ----


def test_legacy_request_cannot_be_submitted_or_queried_as_a_run(client):  # noqa: F811
    assert post(client, request_id=RID).status_code == 201
    runs = "https://testserver/v1/runs"
    for response in (
        client.get(f"{runs}?request_id={RID}", headers=AUTH),
        client.post(runs, headers=AUTH, json={"url": ZVIDEO, "request_id": RID}),
    ):
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"


def test_managed_credentials_cannot_claim_or_lookup_legacy_ids(client, summary_settings):  # noqa: F811
    identities = IdentityStore(summary_settings.db_path)
    admin = identities.local_admin()
    device = identities.approve_device(admin, app="beer", targets=["work"])
    original = submit(client, ZVIDEO, request_id=RID)
    for token in (admin, device):
        headers = {"Authorization": f"Bearer {token}"}
        for path in ("/links", "/videos"):
            denied = client.post(path, headers=headers, json={"request_id": "new", "url": ZVIDEO, "caller": "legacy"})
            assert_error(denied, 401, "UNAUTHORIZED")
        assert_error(client.get(f"/links/requests/{RID}", headers=headers), 401, "UNAUTHORIZED")
    assert_error(lookup(client, "new"), 404, "REQUEST_NOT_FOUND")
    assert lookup(client).json()["id"] == original["id"]


def test_device_routes_do_not_fall_back_to_legacy_links(client, summary_settings):  # noqa: F811
    identities = IdentityStore(summary_settings.db_path)
    device = identities.approve_device(identities.local_admin(), app="beer", targets=["work"])
    headers = {"Authorization": f"Bearer {device}"}
    base = "https://testserver/v1"
    assert client.get(f"{base}/identity", headers=headers).status_code == 200
    submit(client, ZVIDEO, request_id=RID)
    assert client.get(f"{base}/links/requests/{RID}", headers=headers).status_code == 404
    assert client.post(f"{base}/links", headers=headers, json={"url": ZVIDEO, "request_id": RID}).status_code == 404


# ---- 删除之后 ----


def test_deleted_task_is_not_created_again(client):  # noqa: F811
    rec_id = post(client, request_id=RID).json()["id"]
    wait_for(client, rec_id, ready)
    assert client.delete(f"/recordings/{rec_id}", headers=AUTH).status_code == 204

    assert_error(post(client, request_id=RID), 410, "REQUEST_TASK_DELETED")
    assert_error(lookup(client), 410, "REQUEST_TASK_DELETED")
    assert_error(post(client, request_id=RID, prefer="platform"), 409, "REQUEST_CONFLICT")
    assert recordings(client) == []


# ---- 并发 ----


def test_concurrent_submits_create_one_task(client, fake_beebox):  # noqa: F811
    barrier = threading.Barrier(8)

    def go(_):
        barrier.wait()
        return post(client, request_id=RID)

    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(go, range(8)))
    assert sorted(r.status_code for r in replies) == [200] * 7 + [201]
    [rec_id] = {r.json()["id"] for r in replies}
    wait_for(client, rec_id, ready)
    assert len(recordings(client)) == 1
    assert len(fake_beebox.sources) == 1


def test_concurrent_aliases_with_different_intents_accept_only_one(client, fake_beebox):  # noqa: F811
    barrier = threading.Barrier(2)

    def go(path, prefer):
        barrier.wait()
        return post(client, path=path, request_id=RID, prefer=prefer)

    with ThreadPoolExecutor(2) as pool:
        replies = pool.map(go, ("/links", "/videos"), ("asr", "platform"))
        accepted, conflict = sorted(replies, key=lambda r: r.status_code)
    assert accepted.status_code == 201
    assert_error(conflict, 409, "REQUEST_CONFLICT")
    task = lookup(client).json()
    assert task["id"] == accepted.json()["id"] and task["prefer"] == accepted.json()["prefer"]
    wait_for(client, task["id"], ready)
    assert len(recordings(client)) == len(fake_beebox.sources) == 1


def test_concurrent_connections_create_one_task(tmp_path):
    stores = [Store(tmp_path / "home.sqlite3") for _ in range(6)]
    barrier = threading.Barrier(len(stores))

    def go(i):
        barrier.wait()
        return stores[i].create_link_request(RID, f"rec-{i}", ZVIDEO, "asr")

    with ThreadPoolExecutor(len(stores)) as pool:
        results = list(pool.map(go, range(len(stores))))
    assert sum(created for _, created in results) == 1
    [rec_id] = {request["recording_id"] for request, _ in results}
    assert [r["id"] for r in stores[0].all()] == [rec_id]
    for s in stores:
        s.close()


def test_failed_recording_insert_rolls_back_the_request(tmp_path):
    store = Store(tmp_path / "home.sqlite3")
    store.create("taken", "x", "")
    with pytest.raises(sqlite3.IntegrityError):
        store.create_link_request(RID, "taken", ZVIDEO, "asr")
    assert store.get_link_request(RID) is None
    # 连接没有卡在事务里，同一个编号还能用
    _, created = store.create_link_request(RID, "rec-1", ZVIDEO, "asr")
    assert created
    store.close()


# ---- 丢响应、重启、升级 ----


def test_lost_response_then_replay_gets_the_same_task(client, fake_beebox):  # noqa: F811
    body = json.dumps({"url": ZVIDEO, "request_id": RID}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/links", "raw_path": b"/links", "query_string": b"", "root_path": "",
             "headers": [(b"authorization", AUTH["Authorization"].encode()), (b"content-type", b"application/json")],
             "client": ("test", 1), "server": ("test", 80)}
    dropped = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        dropped.append(message["type"])
        raise OSError("连接已断开")

    async def submit_and_drop():
        try:
            await client.app(scope, receive, send)
        except Exception:  # noqa: BLE001 - 发不出响应的异常不关心
            pass

    client.portal.call(submit_and_drop)
    assert dropped[0] == "http.response.start"

    found = lookup(client)
    assert found.status_code == 200
    again = post(client, request_id=RID)
    assert again.status_code == 200 and again.json()["id"] == found.json()["id"]
    wait_for(client, found.json()["id"], ready)
    assert len(recordings(client)) == 1
    assert len(fake_beebox.sources) == 1


def test_request_survives_restart_even_without_brew(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        rec_id = post(c, url=SHARE_LINK, request_id=RID).json()["id"]
        wait_for(c, rec_id, ready)
    # 重启后 Brew 配置没了：已受理的编号照样能核对，新编号才报没配
    with start_home(replace(summary_settings, brew_base_url="", brew_token=""), fake_beebox, fake_brew) as c:
        assert lookup(c).json()["id"] == rec_id
        again = post(c, url=SHARE_LINK, request_id=RID)
        assert again.status_code == 200 and again.json()["id"] == rec_id
        assert_error(post(c, url=SHARE_LINK, request_id="another"), 503, "BREW_NOT_CONFIGURED")
        assert_error(lookup(c, "another"), 404, "REQUEST_NOT_FOUND")


@pytest.mark.parametrize("url", [ZVIDEO, SHARE_LINK])
def test_task_committed_but_not_started_resumes_after_restart(
        summary_settings, fake_beebox, fake_brew, monkeypatch, url):  # noqa: F811
    # 事务已提交、流水线还没启动时进程退出
    with monkeypatch.context() as m:
        m.setattr(Pipeline, "start", lambda self, rec_id: None)
        with start_home(summary_settings, fake_beebox, fake_brew) as c:
            rec_id = post(c, url=url, request_id=RID).json()["id"]
    assert fake_beebox.sources == [] and fake_brew.resolved == []

    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        wait_for(c, rec_id, ready)
        assert post(c, url=url, request_id=RID).json()["id"] == rec_id
        assert len(recordings(c)) == 1
    assert len(fake_beebox.sources) == 1


def test_old_database_accepts_request_ids(summary_settings, fake_beebox, fake_brew, tmp_path):  # noqa: F811
    old_db = tmp_path / "old.sqlite3"
    make_old_db(old_db)
    with start_home(replace(summary_settings, db_path=old_db), fake_beebox, fake_brew) as c:
        assert_error(lookup(c), 404, "REQUEST_NOT_FOUND")
        assert post(c, request_id=RID).status_code == 201
        assert post(c, request_id=RID).status_code == 200
        old = c.get("/recordings/old-1", headers=AUTH).json()
        assert old["filename"] == "旧录音.m4a" and old["summary"] == "旧的摘要"
        assert len(recordings(c)) == 2


def test_unrelated_link_requests_table_is_left_alone(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    """旧库里有一张别的功能建的 link_requests，列不一样：不冲突，也不动里面的数据。"""
    db = sqlite3.connect(summary_settings.db_path)
    db.execute("CREATE TABLE link_requests (request_key TEXT PRIMARY KEY, digest TEXT NOT NULL,"
               " rec_id TEXT NOT NULL UNIQUE)")
    db.execute("INSERT INTO link_requests VALUES ('key-1', 'digest', 'rec-1')")
    db.commit()
    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        created = post(c, request_id=RID)
        assert created.status_code == 201, created.text
        assert lookup(c).json()["id"] == created.json()["id"]
    assert db.execute("SELECT * FROM link_requests").fetchall() == [("key-1", "digest", "rec-1")]
    db.close()
