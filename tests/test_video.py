"""视频链接转写、按原号续查和交付续期。节点与站点均为合成响应。"""

import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from home_service import recovery

from .conftest import bearer, business
from .test_catalog import ADMIN, CATALOG, admin, approve_voice, beer, change, identities, managed
from .test_delivery import ack
from .test_inbox import confirm, submit
from .test_managed_transcription import Voice, prepare, until, voice

NAME = "video.transcribe"
URL = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"


@pytest.fixture
def site(voice, monkeypatch):
    voice.capability["platforms"] = ["bilibili", "youtube", "x", "zhihu"]
    voice.capability["link_readiness"] = {key: {"asr": True, "asr_without_diarization": True, "subtitles": False}
                                          for key in voice.capability["platforms"]}
    voice.source = {"type": "url", "url": URL, "platform": "bilibili", "title": "合成 标题", "author": "作者",
                    "duration_ms": 61000, "text_source": "asr", "part": 2, "part_title": "第二集", "page_url": None}
    voice.bodies = []
    voice.create_status = 201

    async def respond(request):
        if request.method == "POST" and request.url.path == "/v1/jobs":
            voice.calls.append("/v1/jobs")
            voice.bodies.append(json.loads(request.content))
            if voice.timeout == "/v1/jobs":
                voice.timeout = None
                raise httpx.ReadTimeout("synthetic")
            if voice.create_status != 201:
                return httpx.Response(voice.create_status, json={"error_code": "UNSUPPORTED_URL", "stage": "request"})
            return httpx.Response(201, json={"id": "job-42", "kind": "transcription", "status": "queued",
                                             "source": voice.source | {"text_source": "platform_pending"},
                                             "retryable": False})
        return await voice.respond(request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return voice


def offered(client, beer, name=NAME):
    return next(op for op in business(client, beer) if op["id"] == name)


def form(client, beer, url=URL, **options):
    return dict(operation=NAME, major=1, offer_revision=offered(client, beer)["offer_revision"],
                delivery_target="work", input={"kind": "link.url", "url": url}, options=options)


def start(client, admin, beer, url=URL, **options):
    approve_voice(client, admin)
    intent = form(client, beer, url, **options)
    plan = client.post("/v1/plans", headers=beer, json=intent)
    assert plan.status_code == 200, plan.text
    plan = plan.json()
    assert confirm(client, beer, plan).status_code == 200
    body = dict(intent, plan_id=plan["plan_id"], request_id="one")
    response = submit(client, beer, body)
    assert response.status_code == 202, response.text
    assert submit(client, beer, body).json()["run_id"] == response.json()["run_id"]
    return response.json()


def contents(client, beer, run):
    result = client.get(run["status_url"] + "/result", headers=beer).json()
    return result, {a["role"]: client.get("/v1/artifacts/" + a["id"] + "/content", headers=beer).content
                    for a in result["artifacts"]}


@pytest.mark.parametrize("url,platform", [
    (URL, "bilibili"), ("https://b23.tv/abc123", "bilibili"), ("https://www.youtube.com/watch?v=a1", "youtube"),
    ("https://youtu.be/a1", "youtube"), ("https://www.zhihu.com/zvideo/123", "zhihu")])
def test_supported_link_is_transcribed_and_delivered_with_verified_source(site, admin, beer, url, platform):
    site.source.update(url=url, platform=platform)
    site.status = "succeeded"
    with managed() as client:
        run = start(client, admin, beer, url)
        assert until(client, beer, run, lambda r: r["status"] == "succeeded")["step"] == "transcription"
        result, files = contents(client, beer, run)
        assert result["source"] == json.loads(files["source.json"]) == dict(
            kind="link.url", content_kind="video", url=url, platform=platform, title="合成 标题", author="作者",
            duration_ms=61000, text_source="asr", part=2, part_title="第二集", verified=True)
        assert files["transcript.md"].decode() == site.exports["md"][1]
        assert files["subtitles.srt"].decode() == site.exports["srt"][1] and result["missing"] == []
    assert site.bodies == [{"kind": "transcription", "source": {"type": "url", "url": url},
                            "options": {"prefer": "asr"}}]


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/", "https://user@www.youtube.com/watch?v=1", "https://www.youtube.com:444/watch?v=1",
    "https://www.zhihu.com/question/1", "https://x.com/a/status/1", "https://example.org/v",
    "https://www.youtube.com/redirect?q=https://example.org", "看这个 https://b23.tv/a", "https://b23.tv/ a"])
def test_unsupported_link_rejected_before_any_plan(site, admin, beer, url):
    with managed() as client:
        approve_voice(client, admin)
        response = client.post("/v1/plans", headers=beer, json=form(client, beer, url))
        assert response.status_code == 400 and response.json()["code"] == "UNSUPPORTED_LINK"
        assert not site.bodies


def test_readiness_changes_do_not_invalidate_grant_and_are_explained(site, admin, beer):
    site.capability["link_readiness"]["youtube"] = {"asr": False, "asr_without_diarization": False, "subtitles": False}
    with managed() as client:
        approve_voice(client, admin)
        before = offered(client, beer)
        assert before["input"]["unavailable"] == [{"platform": "youtube", "reason": "site_unready"}]
        blocked = client.post("/v1/plans", headers=beer, json=form(client, beer, "https://youtu.be/a"))
        assert blocked.status_code == 409 and blocked.json()["code"] == "PLATFORM_UNAVAILABLE"
        site.capability["link_readiness"]["youtube"].update(asr=True)
        site.capability["link_readiness"]["bilibili"].update(asr=False, subtitles=True)
        change(client, admin, "test", client.get(ADMIN, headers=bearer(admin)).json()["connections"][0]["revision"])
        after = offered(client, beer)
        assert after["input"]["unavailable"] == [{"platform": "bilibili", "reason": "subtitles_only"}]
        assert after["offer_revision"] == before["offer_revision"]
        assert client.post("/v1/plans", headers=beer, json=form(client, beer)).status_code == 409
        assert client.post("/v1/plans", headers=beer, json=form(client, beer, prefer_subtitles=True)).status_code == 200


@pytest.mark.parametrize("name", [NAME, "text.summarize"])
def test_offer_matches_offline_contract(site, admin, beer, name):
    from home_service import summary, video

    sample = json.loads((Path(__file__).parents[1] / "contracts/v1/operations.json").read_text())[name]
    if name == NAME:
        offer = video.offer({"speech.transcribe": site.capability})
    else:
        offer = summary.offer({name: {"model": "example/a"}})
    assert offer == sample


TABLES = ["home_transcription_attempts", "home_essay_attempts", "home_jobs", "home_article_steps", "home_link_video"]
IDLE = {"home_essay_attempts": "queued", "home_jobs": "queued"}


@pytest.mark.parametrize("table", TABLES)
def test_upgrade_releases_runs_stopped_for_manual_checking(identities, tmp_path, table):
    managed()
    with sqlite3.connect(tmp_path / "home.sqlite3") as db:
        extra = {"home_transcription_attempts": {"step_request_id": "k"}}.get(table, {})
        for run, reason in (("a", "submission_unknown"), ("b", "remote_cancel_unavailable")):
            values = {"run_id": run, "attempt": 1, "state": "waiting", "reason": reason,
                      **{key: value + run for key, value in extra.items()}}
            db.execute(f"INSERT INTO {table}({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                       tuple(values.values()))
    managed()
    with sqlite3.connect(tmp_path / "home.sqlite3") as db:
        assert db.execute(f"SELECT state,retryable FROM {table} ORDER BY run_id").fetchall() == [
            ("failed", 1), ("cancelled", 0)]


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("state,reason,job,resumed", [
    ("waiting", "node_unverified", "j1", True), ("failed", "read_interrupted", "j1", True),
    ("waiting", "node_unverified", None, True), ("waiting", "approval_required", "j1", True),
    ("failed", "submission_unknown", None, False), ("cancelled", "remote_cancel_unavailable", "j1", False),
    ("failed", "transcription_failed", "j1", False)])
def test_every_operation_resumes_after_node_returns(identities, tmp_path, table, state, reason, job, resumed):
    path = tmp_path / "home.sqlite3"
    managed()
    with sqlite3.connect(path) as db:
        db.execute("""INSERT INTO home_inbox_plans(plan_id,device_id,app,target,offer_revision,size,sha256,expires,
            digest,run_id,accepted_at) VALUES ('p','d','beer','work','o',1,'s',0,'x','r',?)""", (time.time() - 30 * 86400,))
        extra = {"home_transcription_attempts": {"step_request_id": "k"},
                 "home_article_steps": {"step": "collect"}, "home_link_video": {"step": "transcription"}}.get(table, {})
        for attempt, fields in ((1, dict(state="failed", reason="read_interrupted", job_id="old")),
                                (2, dict(state=state, reason=reason, job_id=job))):
            values = {"run_id": "r", "attempt": attempt, "next_check": time.time() - 4000, **fields, **extra}
            if "step_request_id" in values:
                values["step_request_id"] += str(attempt)
            db.execute(f"INSERT INTO {table}({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                       tuple(values.values()))
        recovery.resume(db)
        rows = db.execute(f"SELECT state,job_id FROM {table} ORDER BY attempt").fetchall()
        assert rows == [("failed", "old"), (state if not resumed else "running" if job else IDLE.get(table, "pending"), job)]


def test_platform_subtitles_only_when_requested(site, admin, beer):
    site.source["text_source"] = "platform_manual"
    site.status = "succeeded"
    with managed() as client:
        run = start(client, admin, beer, prefer_subtitles=True)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert contents(client, beer, run)[0]["source"]["text_source"] == "platform_manual"
    assert "options" not in site.bodies[0]


@pytest.mark.parametrize("field,value", [
    ("url", "https://www.bilibili.com/video/other"), ("platform", "youtube"), ("text_source", "platform_auto"),
    ("title", 1), ("duration_ms", -1)])
def test_mismatched_source_is_never_delivered(site, admin, beer, field, value):
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: "/v1/jobs/job-42" in site.calls)
        site.source[field] = value
        site.status = "succeeded"
        state = until(client, beer, run, lambda r: r["status"] == "failed")
        assert state["reason"] == "result_invalid"
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]


@pytest.mark.parametrize("code,reason", [
    ("VIDEO_LOGIN_REQUIRED", "login_required"), ("DOWNLOAD_TIMEOUT", "download_failed"),
    ("NO_AUDIO_STREAM", "no_audio"), ("SOMETHING_ELSE", "transcription_failed")])
def test_node_failure_reports_stable_reason_and_retries_same_job(site, admin, beer, code, reason):
    site.status = "failed"
    site.job_fields = {"error_code": code, "message": "private detail"}
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda r: r["status"] == "failed")
        assert state["reason"] == reason and state["retryable"] and "private" not in str(state)
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 202
        until(client, beer, run, lambda r: r["attempt"] == 2 and r["status"] == "failed")
        assert site.calls.count("/v1/jobs") == site.calls.count("/v1/jobs/job-42/retry") == 1


def test_node_rejecting_link_or_silent_video_is_final(site, admin, beer):
    site.create_status = 400
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda r: r["status"] == "failed")
        assert state["reason"] == "link_rejected" and not state["retryable"]


def test_video_without_speech_is_reported(site, admin, beer):
    site.status = "succeeded"
    site.result.update(text="", segments=[], paragraphs=[])
    with managed() as client:
        run = start(client, admin, beer)
        assert until(client, beer, run, lambda r: r["status"] == "failed")["reason"] == "no_speech"


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_acceptance_adopts_known_job_or_sends_again(site, admin, beer, accepted):
    site.timeout, site.accepted, site.status = "/v1/jobs", accepted, "succeeded"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert site.calls.count("/v1/jobs") == (1 if accepted else 2)


def test_restart_continues_known_job(site, admin, beer):
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: "/v1/jobs/job-42" in site.calls)
    site.status = "succeeded"
    with managed() as client:
        until(client, beer, run, lambda r: r["status"] == "succeeded")
    assert site.calls.count("/v1/jobs") == 1


def age(tmp_path, seconds, column="next_check"):
    with sqlite3.connect(tmp_path / "home.sqlite3") as db:
        for table in ("home_transcription_attempts", "home_jobs"):
            db.execute(f"UPDATE {table} SET {column}={column}-?", (seconds,))


@pytest.mark.parametrize("manual", [True, False])
def test_recording_resumes_after_long_outage_without_new_job(voice, admin, beer, tmp_path, monkeypatch, manual, identities):
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: "/v1/jobs/job-42" in voice.calls)
        with sqlite3.connect(tmp_path / "home.sqlite3") as db:
            db.execute("UPDATE home_transcription_attempts SET state='waiting', reason='node_unverified', next_check=?",
                       (time.time(),))
    voice.status = "succeeded"
    with managed() as client:
        inbox = client.app.state.inbox
        recovery.sweep(inbox)
        assert client.get(run["status_url"], headers=beer).json()["status"] == "waiting"
        if manual:
            assert client.post(run["status_url"] + "/recheck", headers=other).status_code == 403
            assert client.post(run["status_url"] + "/recheck", headers=beer).status_code == 202
        else:
            age(tmp_path, 121)
            recovery.sweep(inbox)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert voice.calls.count("/v1/jobs") == voice.calls.count("/v1/files") == 1


def test_cancelled_run_is_not_resumed(site, admin, beer, tmp_path):
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda _: "/v1/jobs/job-42" in site.calls)
        cancelled = client.post(run["status_url"] + "/cancel", headers=beer).json()
        assert cancelled["reason"] == "remote_cancel_unavailable"
        assert client.post(run["status_url"] + "/recheck", headers=beer).json() == cancelled


def test_old_deadline_is_lifted_on_upgrade(site, admin, beer, tmp_path):
    site.status = "succeeded"
    with managed() as client:
        run = start(client, admin, beer)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
    with sqlite3.connect(tmp_path / "home.sqlite3") as db:
        db.execute("UPDATE home_original_deliveries SET expires_at=1")
    with managed() as client:
        [item] = client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        assert item["status"] == "pending"
        manifest = client.get("/v1/deliveries/" + item["delivery_id"] + "/result", headers=beer).json()
        assert manifest["expires_at"] == "9999-12-31T23:59:59Z"


def polled(client, beer, run, **expected):
    return until(client, beer, run, lambda r: all(r.get(key) == value for key, value in expected.items()))


def test_title_stage_and_progress_follow_the_node_and_never_go_back(site, admin, beer, monkeypatch):
    from home_service import managed_job

    site.source.update(title=None, part_title=None)
    with managed() as client:
        run = start(client, admin, beer)
        assert not {"title", "stage", "progress"} & run.keys()
        # 轮询间隔固定为 3 秒，测试里直接把下次检查提前。
        update = managed_job.update
        monkeypatch.setattr(managed_job, "update", lambda *a, **k: update(*a, **k | {"delay": 0}))
        site.job_fields = {"stage": "intake", "progress": .15}
        first = polled(client, beer, run, stage="intake", progress=.15)
        assert "title" not in first and first["status"] == "running"
        site.source.update(title=" 合成\n标题 ", part_title="第二集")
        # 下载完重新排队，节点进度归零。
        site.job_fields = {"stage": "queued", "progress": 0.0}
        queued = polled(client, beer, run, stage="queued")
        assert (queued["progress"], queued["title"], queued["part"], queued["part_title"]) == (.15, "合成 标题", 2, "第二集")
        site.job_fields = {"stage": "transcribe", "progress": .62}
        polled(client, beer, run, stage="transcribe", progress=.62)
        site.status = "succeeded"
        done = polled(client, beer, run, status="succeeded")
        assert done["title"] == "合成 标题" and not {"stage", "progress"} & done.keys()


@pytest.mark.parametrize("fields", [
    {"stage": "C:\\private", "progress": "62"}, {"stage": None, "progress": True}, {"stage": 3, "progress": 1.5},
    {"progress": -1}, {"source_extra": 1}])
def test_unusable_progress_is_ignored_without_failing_the_run(site, admin, beer, fields):
    site.source.update(title=7, part="2", part_title=[])
    site.job_fields = fields
    with managed() as client:
        run = start(client, admin, beer)
        running = polled(client, beer, run, status="running")
        time.sleep(.6)
        running = client.get(run["status_url"], headers=beer).json()
        assert running["status"] == "running"
        assert not {"title", "part", "part_title", "stage", "progress"} & running.keys()


def test_retry_starts_progress_over(site, admin, beer):
    site.job_fields = {"stage": "transcribe", "progress": .8}
    with managed() as client:
        run = start(client, admin, beer)
        polled(client, beer, run, progress=.8)
        site.status, site.job_fields = "failed", {"stage": "failed", "progress": 1.0}
        failed = polled(client, beer, run, status="failed")
        assert failed["title"] == "合成 标题" and not {"stage", "progress"} & failed.keys()
        site.status, site.job_fields = "running", {"stage": "intake", "progress": .1}
        site.block = "/v1/jobs/job-42"
        retried = client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).json()
        assert "progress" not in retried and retried["title"] == "合成 标题"
        site.block = None
        assert polled(client, beer, run, attempt=2, stage="intake")["progress"] == .1
