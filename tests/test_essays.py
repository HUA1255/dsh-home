"""essay 任务：POST/GET/DELETE /essays 转交 Brew 的 essay 任务。契约以 brew 的 openapi.json 为准。"""

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from home_service.essays import EssayStore

from .conftest import AUTH
from .fake_brew import essay_result
from .test_summary import fake_brew, start_home, summary_settings  # noqa: F401 - pytest 夹具


@pytest.fixture
def client(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        yield c


def submit(client, **body):
    r = client.post("/essays", headers=AUTH, json=body)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["status"] == "running"
    return created["id"]


def wait_essay(client, essay_id, status=("succeeded", "failed"), timeout=5.0):
    deadline = time.monotonic() + timeout
    while True:
        r = client.get(f"/essays/{essay_id}", headers=AUTH)
        assert r.status_code == 200, r.text
        body = r.json()
        if body["status"] in status:
            return body
        if time.monotonic() > deadline:
            raise AssertionError(f"等待超时，当前：{body}")
        time.sleep(0.02)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("等待超时")
        time.sleep(0.02)


# ---- 提交、轮询、成功 ----


def test_essay_without_prompt_succeeds_and_brew_job_is_deleted(client, fake_brew):
    essay_id = submit(client)

    body = wait_essay(client, essay_id)

    assert body == {"id": essay_id, "status": "succeeded", "result": essay_result()}
    assert fake_brew.submitted_of("essay") == [{"kind": "essay", "avoid_titles": []}]
    wait_until(lambda: len(fake_brew.deleted) == 1)
    assert fake_brew.jobs == {}


def test_prompt_and_avoid_titles_are_passed_to_brew(client, fake_brew):
    essay_id = submit(client, prompt="  海洋  ", avoid_titles=["鲸落", " ", "深海热泉"])

    wait_essay(client, essay_id)

    assert fake_brew.submitted_of("essay") == [
        {"kind": "essay", "prompt": "海洋", "avoid_titles": ["鲸落", "深海热泉"]}]


@pytest.mark.parametrize("body", [
    {"prompt": "长" * 201},
    {"prompt": 3},
    {"avoid_titles": "鲸落"},
    {"avoid_titles": [1]},
    {"avoid_titles": [f"标题{i}" for i in range(101)]},
])
def test_invalid_request_is_rejected_before_brew(client, fake_brew, body):
    r = client.post("/essays", headers=AUTH, json=body)

    assert r.status_code == 400
    assert r.json()["error_code"] == "INVALID_REQUEST"
    assert fake_brew.submitted_of("essay") == []


# ---- 失败 ----


@pytest.mark.parametrize("code,retryable", [
    ("SEARCH_NOT_CONFIGURED", False),
    ("SEARCH_RATE_LIMITED", True),
    ("ESSAY_NOT_ENOUGH_SOURCES", True),
    ("ESSAY_NO_CITATIONS", True),
    ("MODEL_UPSTREAM_ERROR", True),
])
def test_brew_failure_is_passed_through(client, fake_brew, code, retryable):
    fake_brew.kind_scripts = {"essay": [["running", "failed"]]}
    fake_brew.kind_fail_codes = {"essay": code}
    fake_brew.fail_retryable = retryable
    essay_id = submit(client)

    body = wait_essay(client, essay_id)

    assert body["status"] == "failed"
    assert body["error_code"] == code
    assert body["retryable"] is retryable
    assert code in body["error"]
    assert "result" not in body
    wait_until(lambda: len(fake_brew.deleted) == 1)


def test_brew_unreachable_fails_retryable(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    def down(request):
        raise httpx.ConnectError("connection refused")

    with start_home(summary_settings, fake_beebox, fake_brew, brew_transport=httpx.MockTransport(down)) as c:
        essay_id = submit(c)
        body = wait_essay(c, essay_id)

    assert body["status"] == "failed"
    assert body["error_code"] == "BREW_UNREACHABLE"
    assert body["retryable"] is True


def test_short_outage_while_polling_is_tolerated(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    """文章要写几分钟：轮询时偶尔连不上 Brew 不算失败。"""
    inner = httpx.ASGITransport(app=fake_brew.app)
    blips = {"left": 3}

    class Flaky(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if request.method == "GET" and request.url.path.count("/") == 3 and blips["left"] > 0:
                blips["left"] -= 1
                raise httpx.ConnectError("blip")
            return await inner.handle_async_request(request)

    with start_home(summary_settings, fake_beebox, fake_brew, brew_transport=Flaky()) as c:
        body = wait_essay(c, submit(c))

    assert blips["left"] == 0
    assert body["status"] == "succeeded"


def test_not_configured_returns_503(client_without_brew):
    r = client_without_brew.post("/essays", headers=AUTH, json={})

    assert r.status_code == 503
    assert r.json()["error_code"] == "BREW_NOT_CONFIGURED"


@pytest.fixture
def client_without_brew(start):
    with start() as c:
        yield c


def test_unknown_essay_is_404(client):
    assert client.get("/essays/nope", headers=AUTH).status_code == 404
    assert client.delete("/essays/nope", headers=AUTH).status_code == 404


# ---- 重启续等 ----


def test_restart_keeps_waiting_for_the_same_brew_job(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    fake_brew.kind_scripts = {"essay": [["running"]]}  # 一直在写
    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        essay_id = submit(c, prompt="海洋")
        wait_until(lambda: len(fake_brew.jobs) == 1 and fake_brew.count("GET", "/v1/jobs/") >= 2)
        assert c.get(f"/essays/{essay_id}", headers=AUTH).json()["status"] == "running"

    # 重启期间 Brew 写完了
    (job,) = fake_brew.jobs.values()
    job["seq"], job["step"] = ["succeeded"], 0

    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        body = wait_essay(c, essay_id)
        wait_until(lambda: fake_brew.deleted == [job["id"]])

    assert body["status"] == "succeeded"
    assert len(fake_brew.submitted_of("essay")) == 1  # 没有重新提交


def test_restart_before_submit_submits_once(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    """提交 Brew 之前服务就停了（记录里没有 Brew 任务 id）：重启后补交一次。"""
    store = EssayStore(summary_settings.db_path)
    row = store.create("", [])
    store.close()

    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        body = wait_essay(c, row["id"])

    assert body["status"] == "succeeded"
    assert len(fake_brew.submitted_of("essay")) == 1


# ---- 删除、清理 ----


def test_delete_running_essay_cancels_and_deletes_brew_job(client, fake_brew):
    fake_brew.kind_scripts = {"essay": [["running"]]}
    essay_id = submit(client)
    wait_until(lambda: len(fake_brew.jobs) == 1)
    (job_id,) = fake_brew.jobs

    r = client.delete(f"/essays/{essay_id}", headers=AUTH)

    assert r.status_code == 204
    assert client.get(f"/essays/{essay_id}", headers=AUTH).status_code == 404
    assert fake_brew.deleted == [job_id]


def test_finished_essays_are_purged_after_7_days(summary_settings):  # noqa: F811
    store = EssayStore(summary_settings.db_path)
    old, recent, running = store.create("", []), store.create("", []), store.create("", [])
    store.update(old["id"], status="succeeded", result=json.dumps({}))
    store.update(recent["id"], status="failed", error_code="X")
    eight_days_ago = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    db = sqlite3.connect(summary_settings.db_path, isolation_level=None)
    db.execute("UPDATE essays SET finished_at = ? WHERE id = ?", (eight_days_ago, old["id"]))
    db.close()

    assert store.purge() == 1
    assert store.get(old["id"]) is None
    assert store.get(recent["id"]) is not None and store.get(running["id"]) is not None
    store.close()


def test_cleanup_write_failure_keeps_essay_on_restart(summary_settings, fake_beebox, fake_brew):
    fake_brew.kind_scripts = {"essay": [["running"]]}
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        essay_id = submit(client)
        wait_until(lambda: any(path.startswith("/v1/jobs/") for _, path in fake_brew.requests))
        with sqlite3.connect(summary_settings.db_path) as db:
            db.execute("""CREATE TRIGGER full BEFORE INSERT ON home_node_cleanup
                BEGIN SELECT RAISE(ABORT, 'full'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="full"):
            client.delete(f"/essays/{essay_id}", headers=AUTH)
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        assert client.get(f"/essays/{essay_id}", headers=AUTH).status_code == 200
    assert not fake_brew.deleted


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_terminal_cleanup_write_failure_resumes_same_job(summary_settings, fake_beebox, fake_brew, outcome):
    import asyncio
    from home_service.brew import BrewClient
    from home_service.essays import Essays
    from home_service.store import Store

    path = summary_settings.db_path
    fake_brew.kind_scripts = {"essay": [[outcome]]}
    ledger = Store(path)
    store = EssayStore(path)
    essay_id = store.create("", [])["id"]

    async def run():
        brew = BrewClient(summary_settings.brew_base_url, summary_settings.brew_token,
                          transport=httpx.ASGITransport(app=fake_brew.app), ledger=ledger)
        essays = Essays(store, brew, poll_interval=0)
        essays.start(essay_id)
        await essays.wait(essay_id)
        await brew.aclose()

    with sqlite3.connect(path) as db:
        db.execute("""CREATE TRIGGER full BEFORE INSERT ON home_node_cleanup
            BEGIN SELECT RAISE(ABORT, 'full'); END""")
        asyncio.run(run())
        assert store.get(essay_id)["status"] == "running"
        db.execute("DROP TRIGGER full")
    store.close()
    ledger.close()
    assert not fake_brew.deleted
    (job_id,) = fake_brew.jobs
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        assert wait_essay(client, essay_id)["status"] == outcome
        wait_until(lambda: fake_brew.deleted == [job_id])
    assert len(fake_brew.submitted_of("essay")) == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT node,job_id,status,policy FROM home_node_cleanup").fetchall() == [
            ("brew", job_id, "deleted", "confirmed")]


def test_purge_keeps_legacy_job_ids_unless_already_recorded(summary_settings, fake_beebox, fake_brew):
    path = summary_settings.db_path
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        confirmed = submit(client)
        wait_essay(client, confirmed)
        wait_until(lambda: len(fake_brew.deleted) == 1)
    (deleted,) = fake_brew.deleted
    store = EssayStore(path)
    old = store.create("", [])["id"]
    with sqlite3.connect(path) as db:
        # 升级前终态行只有 Brew 编号。不同节点的相同编号不能代替 Brew 清理记录。
        db.execute("UPDATE essays SET status='failed', brew_job_id='legacy' WHERE id=?", (old,))
        db.execute("UPDATE essays SET finished_at='2000-01-01' WHERE id IN (?,?)", (old, confirmed))
        db.execute("""INSERT INTO home_node_cleanup(recorded_at,node,job_id,status,policy)
                   VALUES('2000-01-01','beebox','legacy','deleted','confirmed')""")
        db.execute("""CREATE TRIGGER full BEFORE INSERT ON home_node_cleanup
            BEGIN SELECT RAISE(ABORT, 'full'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="full"):
        store.purge()
    assert store.get(old)["brew_job_id"] == "legacy"
    assert store.get(confirmed)["brew_job_id"] == deleted
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER full")
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        for essay_id in (old, confirmed):
            assert client.get(f"/essays/{essay_id}", headers=AUTH).status_code == 404
    with sqlite3.connect(path) as db:
        assert db.execute("""SELECT job_id,status,policy FROM home_node_cleanup
                             WHERE node='brew' ORDER BY event_id""").fetchall() == [
            (deleted, "deleted", "confirmed"), ("legacy", "unconfirmed", "node_retention")]
    assert fake_brew.count("DELETE", "/v1/jobs/") == 1


def test_deleting_finished_essay_does_not_repeat_brew_cleanup(summary_settings, fake_beebox, fake_brew):
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        essay_id = submit(client)
        wait_essay(client, essay_id)
        wait_until(lambda: len(fake_brew.deleted) == 1)
        assert client.delete(f"/essays/{essay_id}", headers=AUTH).status_code == 204
    assert fake_brew.count("DELETE", "/v1/jobs/") == 1
    with sqlite3.connect(summary_settings.db_path) as db:
        assert db.execute("SELECT job_id,status,policy FROM home_node_cleanup").fetchall() == [
            (fake_brew.deleted[0], "deleted", "confirmed")]


def test_interrupted_first_job_id_write_still_accounts_for_accepted_job(summary_settings, fake_beebox, fake_brew):
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        with sqlite3.connect(summary_settings.db_path) as db:
            db.execute("""CREATE TRIGGER full BEFORE UPDATE OF brew_job_id ON essays WHEN NEW.status='running'
                BEGIN SELECT RAISE(ABORT, 'full'); END""")
        essay_id = submit(client)
        assert wait_essay(client, essay_id)["error_code"] == "INTERNAL_ERROR"
        wait_until(lambda: len(fake_brew.deleted) == 1)
    with sqlite3.connect(summary_settings.db_path) as db:
        assert db.execute("SELECT node,job_id,status,policy FROM home_node_cleanup").fetchall() == [
            ("brew", fake_brew.deleted[0], "deleted", "confirmed")]
    assert len(fake_brew.submitted_of("essay")) == fake_brew.count("DELETE", "/v1/jobs/") == 1
