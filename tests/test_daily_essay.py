"""每日短文的定时、跳过条件和归属。时间由测试传入。"""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from .conftest import bearer, revoke
from .test_catalog import admin, beer, identities, managed
from .test_managed_essay import node, setup, start, writer
from .test_managed_transcription import until, voice
from .test_minutes import brew

PATH = "/v1/daily-essay"
ON = {"enabled": True, "target": "work", "timezone": "Asia/Shanghai"}


def at(day, hour, minute=0):
    return datetime(2035, 5, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


def switch(client, beer, body, status=200):
    response = client.post(PATH, headers=beer, json=body)
    assert response.status_code == status, response.text
    return response.json()


def runs(client, beer):
    return client.get(PATH, headers=beer).json()["runs"]


def tick(client, *when):
    client.app.state.inbox.daily_essays.run_due(at(*when))


def test_runs_once_a_day_at_four_and_stops_when_disabled(writer, admin, beer):
    with managed() as client:
        setup(client, admin)
        tick(client, 1, 4)
        assert client.get(PATH, headers=beer).json() == {"enabled": False, "runs": []}
        assert switch(client, beer, ON) == {"enabled": True}
        tick(client, 1, 3, 59)
        assert runs(client, beer) == []
        tick(client, 1, 4)
        tick(client, 1, 4, 1)
        [first] = runs(client, beer)
        assert (first["date"], first["target"]) == ("2035-05-01", "work")
        run = {"status_url": "/v1/runs/" + first["run_id"]}
        until(client, beer, run, lambda x: x["status"] == "succeeded")
        assert client.get("/v1/deliveries?target=work", headers=beer).json()["deliveries"][0]["run_id"] == first["run_id"]
    with managed() as client:
        tick(client, 1, 12)
        assert len(runs(client, beer)) == 1
        writer["essay"] = {**writer["essay"], "title": "第二篇"}
        tick(client, 2, 9)  # 4 点没运行，当天补上
        second = runs(client, beer)[0]
        assert second["date"] == "2035-05-02"
        until(client, beer, {"status_url": "/v1/runs/" + second["run_id"]}, lambda x: x["status"] == "succeeded")
        assert writer["writes"][-1][1] == {"kind": "essay", "prompt": "", "avoid_titles": ["新标题"]}
        assert switch(client, beer, {"enabled": False}) == {"enabled": False}
        tick(client, 3, 4)
        assert len(runs(client, beer)) == 2


def test_enabled_after_four_starts_next_day(writer, admin, beer, identities):
    with managed() as client:
        setup(client, admin)
        switch(client, beer, ON)
        with identities.transaction() as db:
            db.execute("UPDATE home_daily_essays SET enabled_at=?", (at(1, 10),))
        tick(client, 1, 11)
        assert runs(client, beer) == []
        tick(client, 2, 4)
        assert [r["date"] for r in runs(client, beer)] == ["2035-05-02"]


def test_skips_day_with_manual_essay_and_reuses_its_titles(writer, admin, beer, identities):
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda x: x["status"] == "succeeded")
        with identities.transaction() as db:
            db.execute("UPDATE home_inbox_plans SET accepted_at=?", (at(1, 1),))
        switch(client, beer, ON)
        tick(client, 1, 4)
        assert runs(client, beer) == []
        writer["essay"] = {**writer["essay"], "title": "第二篇"}
        tick(client, 2, 4)
        [daily] = runs(client, beer)
        until(client, beer, {"status_url": "/v1/runs/" + daily["run_id"]}, lambda x: x["status"] == "succeeded")
        assert writer["writes"][-1][1]["avoid_titles"] == ["新标题", "旧标题"]


def test_waits_for_node_and_ignores_revoked_or_other_devices(writer, admin, beer, identities):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        switch(client, beer, ON)
        tick(client, 1, 4)
        assert runs(client, beer) == []
        setup(client, admin)
        tick(client, 1, 6)
        assert len(runs(client, beer)) == 1
        assert client.get(PATH, headers=other).json() == {"enabled": False, "runs": []}
        switch(client, other, ON)
        revoke(client, admin, other)
        tick(client, 2, 4)
        assert len(runs(client, beer)) == 2
    with identities.transaction(write=False) as db:
        assert db.execute("SELECT count(*) FROM home_daily_essay_runs").fetchone()[0] == 2


@pytest.mark.parametrize("body,status", [
    ({"enabled": True}, 400), ({**ON, "timezone": "Mars/Base"}, 400), ({**ON, "timezone": "../etc/passwd"}, 400),
    ({**ON, "enabled": 1}, 400), ({**ON, "extra": 1}, 400), ({"enabled": False, "target": "work"}, 400),
    ({**ON, "target": "other"}, 403)])
def test_rejects_invalid_settings(writer, admin, beer, body, status):
    with managed() as client:
        switch(client, beer, body, status)
        assert client.get(PATH, headers=beer).json()["enabled"] is False
        assert client.post(PATH, json=ON).status_code == 401
