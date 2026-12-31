"""真实托管接口、临时收件库和独立的两个合成节点。"""

import json

import httpx
import pytest

from .conftest import bearer
from .fake_brew import NOTE_URL, WECHAT_URL, X_URL, collect_result, resolve_reply, x_post
from .test_article import OPS, PNG, Content, finish, illustrated
from .test_catalog import ADMIN, CATALOG, admin, beer, change, identities, managed
from .test_inbox import confirm, submit
from .test_managed_transcription import until, voice

NAME = "link.organize"


@pytest.fixture
def content(voice, monkeypatch):
    node = Content()
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "content-b")
    monkeypatch.setenv("HOME_BREW_BUSINESS_TOKEN", "restricted")

    async def respond(request):
        if request.url.port == 31415:
            if hasattr(voice, "refresh") and request.url.path == "/v1/jobs/job-42":
                node.resolved = voice.refresh
            if hasattr(voice, "refresh") and request.url.path == "/v1/jobs" and "/v1/jobs" in voice.calls:
                voice.source["url"] = voice.refresh["video_url"]
                voice.status = "succeeded"
                voice.job_fields = {}
            if hasattr(voice, "refresh") and voice.status == "succeeded" and request.url.path.startswith("/v1/jobs"):
                if getattr(voice, "reuse_id", False):
                    return await voice.respond(request)
                request.url = request.url.copy_with(path=request.url.path.replace("job-43", "job-42"))
                response = await voice.respond(request)
                return httpx.Response(response.status_code, headers=response.headers,
                                      content=response.content.replace(b"job-42", b"job-43"))
            if request.url.path.endswith("/result") and hasattr(voice, "conflict"):
                response = await voice.respond(request)
                return httpx.Response(200, json=response.json() | voice.conflict)
            if request.url.path.endswith("/retry"):
                voice.status = "succeeded"
            return await voice.respond(request)
        return await node.respond(request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return node


def approve(client, admin):
    for node in ("beebox", "brew"):
        change(client, admin, "add", 0, node=node)
        change(client, admin, "test", 1, node=node)
        change(client, admin, "approve", 2, node=node,
               capabilities=["speech.transcribe"] if node == "beebox" else ["link.resolve", "content.collect"])
    return client.get(OPS, headers=bearer(admin)).json()


def grant(client, admin, beer):
    view = approve(client, admin)
    assert not client.get(CATALOG, headers=beer).json()["operations"]
    offer = next(op for op in view["operations"] if op["operation"] == NAME)
    body = dict(revision=view["revision"], operation=NAME, app="beer", target="work",
                offer_digest=offer["offer_digest"])
    assert client.post(OPS + "/grant", headers=bearer(admin), json=body).status_code == 200
    [op] = client.get(CATALOG, headers=beer).json()["operations"]
    assert op["id"] == NAME and op["required_outputs"] == ["source.json"]
    return dict(operation=NAME, major=1, offer_revision=op["offer_revision"],
                delivery_target="work", input={"kind": "link.url", "url": WECHAT_URL}, options={})


def test_both_destinations_must_be_approved(content, admin, beer):
    with managed() as client:
        form = grant(client, admin, beer)
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert plan["outputs"] == ["source.json"]
        assert plan["disclosures"] == [
            {"material": "link.url", "destination": "已批准站点（公众号、X、小红书）"},
            {"material": "media.direct", "destination": "家庭语音服务（媒体下载与本地转写）"}]
        assert client.post("/v1/plans", headers=beer, json=dict(form, options={"read_images": True})).status_code == 400
        assert not content.calls


def test_file_only_transcription_never_unlocks_direct(content, voice, admin):
    voice.capability["accepts"] = ["audio.file"]
    with managed() as client:
        assert [op["operation"] for op in approve(client, admin)["operations"]] == ["article.save"]


def start(client, admin, beer, url=WECHAT_URL):
    form = grant(client, admin, beer)
    form["input"]["url"] = url
    plan = client.post("/v1/plans", headers=beer, json=form).json()
    assert confirm(client, beer, plan).status_code == 200
    payload = dict(form, plan_id=plan["plan_id"], request_id="link1")
    run = submit(client, beer, payload).json()
    assert submit(client, beer, payload).json()["run_id"] == run["run_id"]
    return run


def test_article_without_video_uses_original_wechat_url(content, voice, admin, beer):
    with managed() as client:
        run = start(client, admin, beer)
        manifest, files = finish(client, beer, run)
        source = json.loads(files.pop("source.json"))
        assert manifest["source"] == source
        assert source["verified"] and source["content_kind"] == "article"
        assert source["collection_url"] == WECHAT_URL != source["canonical_url"]
        assert source["media_work_id"] is None
        assert files == {"article.md": "整篇文字".encode()}
        assert "/v1/jobs" not in voice.calls
        assert client.get(run["status_url"], headers=beer).json()["branches"]["video"]["status"] == "skipped"


def video(content, voice, kind="video"):
    content.resolved = x_post(kind, video_url="https://video.twimg.com/v.mp4?signature=private")
    voice.source = dict(type="direct", platform="x", page_url=X_URL, url=content.resolved["video_url"],
                        author="Jack")
    voice.status = "succeeded"


def test_video_only_binds_task_and_omits_signed_url(content, voice, admin, beer):
    video(content, voice)
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        manifest, files = finish(client, beer, run)
        status = client.get(run["status_url"], headers=beer).json()
        assert status["branches"]["article"]["status"] == "skipped"
        assert not any(path == "/v1/jobs" for path, _ in content.calls)
        assert voice.calls.count("/v1/jobs") == 1
        source = json.loads(files.pop("source.json"))
        assert source == manifest["source"] and source["content_kind"] == "video"
        assert source["media_work_id"] == source["work_id"] == "20"
        assert source["collection_url"] is None and source["image_count"] == 0
        assert files == {"transcript.md": voice.exports["md"][1].encode(),
                         "subtitles.srt": voice.exports["srt"][1].encode()}
        assert "signature" not in str((status, manifest, files))


def mixed_note(content, voice):
    illustrated(content)
    video(content, voice, "mixed")
    content.collected = dict(content.resolved, files=content.collected["files"][:1])


def test_article_completes_while_speech_is_blocked_and_resumes_once(content, voice, admin, beer):
    mixed_note(content, voice)
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda s: voice.block in voice.calls and
              s["branches"]["article"]["status"] == "succeeded")
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
    voice.block = None
    with managed() as restarted:
        manifest, files = finish(restarted, beer, run)
        assert set(files) == {"source.json", "article.md", "image-0001.png", "transcript.md", "subtitles.srt"}
        assert files["image-0001.png"] == PNG
        assert manifest["source"]["content_kind"] == "mixed"
        assert manifest["source"]["collection_url"] == X_URL
        assert manifest["source"]["media_work_id"] == "20"
        assert voice.calls.count("/v1/jobs") == 1
        assert sum(path == "/v1/jobs" for path, _ in content.calls) == 1
        assert restarted.get(run["status_url"] + "/result", headers=beer).json() == manifest


@pytest.mark.parametrize("side", ["article", "video"])
def test_retry_only_failed_branch_after_restart(content, voice, admin, beer, side):
    mixed_note(content, voice)
    if side == "article":
        content.job.update(status="failed", retryable=True)
    else:
        voice.status = "failed"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        failed = finish(client, beer, run, "failed")
        assert failed["branches"][side]["status"] == "failed" and failed["retryable"]
        assert "succeeded" in {branch["status"] for branch in failed["branches"].values()}
    with managed() as client:
        path = run["status_url"] + "/retry"
        payload = dict(attempt=failed["attempt"])
        assert client.post(path, headers=beer, json=payload).is_success
        assert client.post(path, headers=beer, json=payload).status_code == 409
        manifest, files = finish(client, beer, run)
        assert len(files) == 5 and not manifest["missing"]
        assert voice.calls.count("/v1/jobs/job-42/retry") == (side == "video")
        assert voice.calls.count("/v1/jobs") == 1
        assert sum(path == "/v1/jobs/album/retry" for path, _ in content.calls) == (side == "article")
        assert sum(path == "/v1/jobs" for path, _ in content.calls) == 1


@pytest.mark.parametrize("changed", [False, True])
def test_expired_direct_media_refreshes_only_same_work(content, voice, admin, beer, changed):
    mixed_note(content, voice)
    voice.status = "failed"
    voice.job_fields = {"error_code": "DOWNLOAD_NETWORK_ERROR"}
    voice.refresh = x_post("mixed", canonical_url=X_URL + "1" if changed else X_URL,
                           video_url="https://video.twimg.com/renewed.mp4?signature=renewed")
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        if changed:
            assert finish(client, beer, run, "waiting")["reason"] == "node_unverified"
        else:
            manifest, files = finish(client, beer, run)
            assert "signature" not in str((manifest, files))
            assert files["image-0001.png"] == PNG
        assert voice.calls.count("/v1/jobs") == (1 if changed else 2)
        assert sum(path == "/v1/jobs" for path, _ in content.calls) == 1
        assert sum(path == "/v1/resolve" for path, _ in content.calls) == 2


def test_unknown_video_acceptance_never_reposts_on_restart(content, voice, admin, beer):
    mixed_note(content, voice)
    voice.timeout = "/v1/jobs"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        status = finish(client, beer, run, "waiting")
        assert status["reason"] == "submission_unknown" and status["branches"]["article"]["status"] == "succeeded"
    with managed() as client:
        assert finish(client, beer, run, "waiting") == status
        request = dict(attempt=status["attempt"])
        assert client.post(run["status_url"] + "/retry", headers=beer, json=request).status_code == 409
        assert voice.calls.count("/v1/jobs") == 1


def test_cancel_video_while_dispatching_does_not_publish(content, voice, admin, beer):
    video(content, voice)
    voice.block = "/v1/jobs"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda _: voice.block in voice.calls)
        cancelled = client.post(run["status_url"] + "/cancel", headers=beer)
        voice.block = None
        assert cancelled.is_success and cancelled.json()["reason"] == "remote_cancel_unavailable"
    with managed() as client:
        status = finish(client, beer, run, "waiting")
        assert status["cancel_requested_at"] and not status["retryable"]
        assert voice.calls.count("/v1/jobs") == 1


def test_transient_read_and_optional_subtitle_loss_keep_original_job(content, voice, admin, beer):
    video(content, voice)
    voice.errors["/v1/jobs/job-42/result"] = 503
    voice.exports["srt"] = ("application/x-subrip", "wrong")
    with managed() as client:
        manifest, files = finish(client, beer, start(client, admin, beer, X_URL))
        assert voice.calls.count("/v1/jobs") == 1
        assert voice.calls.count("/v1/jobs/job-42/result") == 2
        assert manifest["missing"] == ["subtitles.srt"]
        assert set(files) == {"source.json", "transcript.md"}


@pytest.mark.parametrize("problem", [
    "video_source", "article_source", "image_missing", "wrong_text", "title_leak", "result_id", "result_media",
])
def test_missing_or_conflicting_evidence_prevents_delivery(content, voice, admin, beer, problem):
    mixed_note(content, voice)
    if problem == "video_source":
        voice.job_fields = dict(source=dict(voice.source, page_url=X_URL + "2"))
    if problem == "result_id":
        voice.conflict = dict(job_id="different")
    if problem == "result_media":
        voice.conflict = dict(source=dict(voice.source, url="https://video.twimg.com/wrong.mp4"))
    if problem == "article_source":
        content.collected["canonical_url"] = X_URL + "2"
    if problem == "image_missing":
        content.collected["files"] = []
    if problem == "wrong_text":
        voice.exports["md"] = ("text/markdown", "# title\n\nwrong")
    if problem == "title_leak":
        voice.exports["md"] = ("text/markdown", voice.exports["md"][1].replace("audio", voice.source["url"]))
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        status = finish(client, beer, run, "waiting")
        assert status["reason"] == "node_unverified" and "signature" not in str(status)


def xhs_mixed(content, voice):
    illustrated(content)
    direct = "https://sns-video-bd.xhscdn.com/clip.mov?signature=private"
    content.resolved = resolve_reply("mixed", video_url=direct, note_id="68a1b2c3d4e5f60718293a4b")
    content.collected = collect_result("mixed", files=()) | {"files": content.collected["files"]}
    voice.status = "succeeded"
    voice.source = dict(type="direct", platform="xiaohongshu", page_url=NOTE_URL, url=direct, title="周末散步", author="小林")


@pytest.mark.parametrize("recovery", ["pending", "retry", "expired"])
def test_legacy_xhs_mixed_without_selected_note_cannot_write_collect(
        content, voice, identities, admin, beer, recovery):
    xhs_mixed(content, voice)
    if recovery == "expired":
        content.errors["/v1/jobs/album/files/second/content"] = httpx.Response(404, json={"error_code": "FILE_NOT_FOUND"})
    else:
        content.job.update(status="failed", retryable=True)
    with managed() as client:
        run = start(client, admin, beer, NOTE_URL)
        failed = finish(client, beer, run, "failed")
        assert failed["branches"]["video"]["status"] == "succeeded"
        assert failed["reason"] == ("collection_expired" if recovery == "expired" else "collect_failed")

    # 合成旧库快照：早期解析不含 note_id，图文分支可能尚未派发。
    with identities.transaction() as db:
        db.execute("UPDATE home_article_runs SET resolved=json_remove(resolved,'$.note_id') WHERE run_id=?",
                   (run["run_id"],))
        if recovery == "pending":
            db.execute("""UPDATE home_article_steps SET state='pending', job_id=NULL, reason=NULL, retryable=0
                          WHERE run_id=? AND step='collect'""", (run["run_id"],))
    content.calls.clear()
    with managed() as client:
        if recovery != "pending":
            assert client.post(run["status_url"] + "/retry", headers=beer,
                               json={"attempt": failed["attempt"]}).status_code == 202
        state = finish(client, beer, run, "waiting")
        assert state["branches"]["article"]["reason"] == "node_unverified"
        assert not any(path == "/v1/jobs" or path.endswith("/retry") for path, _ in content.calls)
        assert voice.calls.count("/v1/jobs") == 1


def test_short_share_binds_resolved_note_and_does_not_expose_direct_media(content, voice, admin, beer):
    xhs_mixed(content, voice)
    link = "https://xhslink.com/a/example"
    with managed() as client:
        manifest, files = finish(client, beer, start(client, admin, beer, link))
        source = manifest["source"]
        assert source["url"] == link and source["canonical_url"] == source["collection_url"] == NOTE_URL
        assert source["media_work_id"] == source["work_id"] == "68a1b2c3d4e5f60718293a4b"
        assert source["image_count"] == 2 and "signature" not in str((manifest, files))


def test_empty_mixed_album_cannot_claim_success(content, voice, admin, beer):
    mixed_note(content, voice)
    content.resolved["images"] = []
    content.collected.update(files=[], images=[])
    with managed() as client:
        status = finish(client, beer, start(client, admin, beer, X_URL), "waiting")
        assert status["reason"] == "node_unverified"


def test_new_media_cannot_reuse_stale_job_number(content, voice, admin, beer):
    video(content, voice)
    voice.status = "failed"
    voice.job_fields = {"error_code": "DOWNLOAD_TIMEOUT"}
    voice.refresh = x_post("video", video_url="https://video.twimg.com/renewed.mp4?signature=renewed")
    voice.reuse_id = True
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        status = finish(client, beer, run, "waiting")
        assert not status["retryable"] and voice.calls.count("/v1/jobs") == 2


def test_direct_authorization_revocation_stops_video_before_job(content, voice, admin, beer):
    video(content, voice)
    # 先核准并试算，待派单复核阻塞时撤销本操作授权。
    with managed() as client:
        form = grant(client, admin, beer)
        form["input"]["url"] = X_URL
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert confirm(client, beer, plan).is_success
        voice.block = "/v1/health"
        voice.calls.clear()
        run = submit(client, beer, dict(form, plan_id=plan["plan_id"], request_id="revoke1")).json()
        until(client, beer, run, lambda _: "/v1/health" in voice.calls)
        assert client.post(OPS + "/revoke", headers=bearer(admin), json=dict(
            revision=1, operation=NAME, app="beer", target="work")).is_success
        voice.block = None
        assert finish(client, beer, run, "waiting")["reason"] == "approval_required"
        assert "/v1/jobs" not in voice.calls


@pytest.mark.parametrize("problem", [None, "job_id", "status", "source", "text", "segments", "paragraphs", "md", "srt", "title"])
def test_only_verified_empty_speech_is_terminal_without_delivery(content, voice, admin, beer, problem):
    mixed_note(content, voice)
    voice.result.update(text="", segments=[], paragraphs=[])
    voice.exports["md"] = ("text/markdown", "# audio\n")
    voice.exports["srt"] = ("application/x-subrip", "\n")
    if problem in ("job_id", "status", "source"):
        voice.conflict = {problem: {"page_url": X_URL} if problem == "source" else "different"}
    elif problem in ("text", "segments", "paragraphs"):
        voice.result[problem] = " " if problem == "text" else [{"text": "unexpected"}]
    elif problem == "title":
        voice.exports["md"] = ("text/markdown", "# " + voice.source["url"] + "\n")
    elif problem:
        voice.exports[problem] = (voice.exports[problem][0], "# audio\n\nunexpected\n")
    expected = "waiting" if problem else "failed"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        status = finish(client, beer, run, expected)
        assert status["reason"] == ("node_unverified" if problem else "no_speech")
        assert not status["retryable"] and status["branches"]["article"]["status"] == "succeeded"
        assert status["branches"]["video"]["reason"] == status["reason"]
        assert client.post(run["status_url"] + "/retry", headers=beer,
                           json={"attempt": status["attempt"]}).status_code == 409
    with managed() as client:
        assert finish(client, beer, run, expected) == status
        assert voice.calls.count("/v1/jobs") == 1
        assert sum(path == "/v1/jobs" for path, _ in content.calls) == 1


@pytest.mark.parametrize("branch", ["video", "article"])
def test_cancel_interrupted_branch_keeps_other_result_and_waits(content, voice, admin, beer, monkeypatch, branch):
    from itertools import count
    from types import SimpleNamespace

    from home_service import article, mixed

    mixed_note(content, voice)
    if branch == "video":
        voice.unavailable = "/v1/jobs/job-42"
    else:
        content.poll_timeout = "/v1/jobs/album"
    monkeypatch.setattr(mixed if branch == "video" else article, "time", SimpleNamespace(time=count(100, 10).__next__))
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        failed = finish(client, beer, run, "failed")
        assert failed["branches"][branch]["reason"] == "read_interrupted"
        cancelled = client.post(run["status_url"] + "/cancel", headers=beer).json()
        assert cancelled["status"] == "waiting" and cancelled["reason"] == "remote_cancel_unavailable"
        assert "succeeded" in {b["status"] for b in cancelled["branches"].values()}
    with managed() as client:
        assert finish(client, beer, run, "waiting") == cancelled
        assert client.post(run["status_url"] + "/retry", headers=beer,
                           json={"attempt": failed["attempt"]}).status_code == 409
        assert voice.calls.count("/v1/jobs") == 1
        assert sum(path == "/v1/jobs" for path, _ in content.calls) == 1


@pytest.mark.parametrize("code", ["X_PROTECTED", "AUTH_FORBIDDEN", "UNKNOWN"])
def test_refresh_site_refusal_is_distinct_from_business_denial(content, voice, admin, beer, code):
    video(content, voice)
    voice.status = "failed"
    voice.job_fields = {"error_code": "DOWNLOAD_TIMEOUT"}
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda _: voice.block in voice.calls)
        stage = "auth" if code == "AUTH_FORBIDDEN" else "resolve"
        content.errors["/v1/resolve"] = httpx.Response(403, json={"stage": stage, "error_code": code})
        voice.block = None
        restricted = code == "X_PROTECTED"
        status = finish(client, beer, run, "failed" if restricted else "waiting")
        assert status["step"] == "refresh" and not status["retryable"]
        assert status["reason"] == ("site_restricted" if restricted else "approval_required")
        assert bool(client.get(CATALOG, headers=beer).json()["operations"]) == restricted
        assert voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize(("first", "sqlite_full"), [("article", False), ("video", False), ("article", True)])
def test_full_disk_at_join_restarts_from_both_local_copies(content, voice, admin, beer, monkeypatch, first, sqlite_full):
    import shutil
    import sqlite3
    from types import SimpleNamespace

    from home_service import article, mixed

    from . import test_article

    image = PNG + bytes(2**20) if sqlite_full else PNG
    monkeypatch.setattr(test_article, "PNG", image)
    mixed_note(content, voice)
    now = 100
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(article, "time", clock)
    monkeypatch.setattr(mixed, "time", clock)
    disk = SimpleNamespace(free=2**30)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: disk)
    if first == "article":
        voice.block = "/v1/jobs/job-42/result"
    else:
        content.job["status"] = "running"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda r: r["branches"].get(first, {}).get("status") == "succeeded")
        # 足够单独保存语音文件和原图，无法再封存整份清单。
        if sqlite_full:
            connect = sqlite3.connect

            def limited(*args, **kwargs):
                db = connect(*args, **kwargs)
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                db.execute(f"PRAGMA max_page_count={pages + 3}")
                return db

            monkeypatch.setattr(sqlite3, "connect", limited)
        else:
            disk.free = 64 * 1024**2 + 128
        voice.block = None
        content.job["status"] = "succeeded"
        now += 10
        paused = until(client, beer, run, lambda r: r.get("reason") or r["status"] == "succeeded")
        assert paused.get("reason") == "insufficient_storage" and paused["status"] == "running"
        assert paused["branches"][first]["status"] == "succeeded"
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]

    if sqlite_full:
        monkeypatch.setattr(sqlite3, "connect", connect)

    def business_calls():
        return content.calls.copy(), [path for path in voice.calls if path.startswith("/v1/jobs")]

    calls = business_calls()
    disk.free = 2**30
    with managed() as client:
        assert client.get(run["status_url"], headers=beer).json() == paused
        now += 60
        manifest, files = finish(client, beer, run)
        assert len(files) == 5 and files["image-0001.png"] == image
        assert files["transcript.md"] == voice.exports["md"][1].encode()
        assert business_calls() == calls
        assert client.get(run["status_url"] + "/result", headers=beer).json() == manifest


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("note", [{}, {"note_id": "68a1b2c3d4e5f60718293a4c"}])
def test_xhs_video_requires_selected_note_id_on_every_resolution(content, voice, admin, beer, refresh, note):
    direct = "https://sns-video-bd.xhscdn.com/clip.mov"
    content.resolved = resolve_reply("video", video_url=direct, **note)
    voice.status = "succeeded"
    voice.source = dict(type="direct", platform="xiaohongshu", page_url=NOTE_URL, url=direct,
                        title="周末散步", author="小林")
    if refresh:
        voice.refresh = dict(content.resolved, video_url=direct + "?new")
        content.resolved["note_id"] = "68a1b2c3d4e5f60718293a4b"
        voice.status = "failed"
        voice.job_fields = {"error_code": "DOWNLOAD_TIMEOUT"}
    with managed() as client:
        run = start(client, admin, beer, NOTE_URL)
        state = finish(client, beer, run, "waiting")
        assert state["reason"] == "node_unverified"
        assert voice.calls.count("/v1/jobs") == int(refresh)


@pytest.mark.parametrize("after", ["", "/result", "/exports/md"])
@pytest.mark.parametrize("cancel", [False, True])
def test_each_video_read_requires_same_node_and_active_branch(content, voice, admin, beer, after, cancel):
    import time

    video(content, voice)
    voice.block = "/v1/jobs/job-42" + after
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda _: voice.block in voice.calls)
        previous = [path for path in voice.calls if path.startswith("/v1/jobs")]
        if cancel:
            assert client.post(run["status_url"] + "/cancel", headers=beer).status_code == 202
        else:
            voice.manifest["instance_id"] = "voice-b"
        voice.block = None
        if cancel:
            time.sleep(.2)
        state = until(client, beer, run, lambda r: r["status"] not in ("running", "queued"))
        assert [path for path in voice.calls if path.startswith("/v1/jobs")] == previous
        assert state["reason"] == ("remote_cancel_unavailable" if cancel else "node_unverified")
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]


def test_cancelled_collection_prevents_retrying_failed_video(content, voice, admin, beer):
    mixed_note(content, voice)
    content.job["status"] = "cancelled"
    voice.status = "failed"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        state = until(client, beer, run, lambda r: r["status"] in ("failed", "cancelled"))
        assert state["branches"]["article"]["status"] == "cancelled"
        assert state["branches"]["video"]["retryable"]
        assert not state["retryable"]
        assert client.post(run["status_url"] + "/retry", headers=beer,
                           json={"attempt": state["attempt"]}).status_code == 409
        assert not any(path.endswith("/retry") for path in voice.calls)


@pytest.mark.parametrize("deny_read", [False, True])
def test_drained_voice_completes_only_original_video_after_default_switch(
        content, voice, admin, beer, monkeypatch, deny_read):
    video(content, voice)
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = start(client, admin, beer, X_URL)
        until(client, beer, run, lambda _: voice.block in voice.calls)
        draining = change(client, admin, "drain", 3)
        assert draining["bound_jobs"] == 1 and draining["waiting"] == 0
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_BASE_URL", "http://127.0.0.1:31415")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_INSTANCE_ID", "voice-a")
    monkeypatch.setenv("HOME_BEEBOX_DRAIN_BUSINESS_TOKEN", "scoped-token")
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "http://127.0.0.1:31417")
    monkeypatch.setenv("HOME_BEEBOX_INSTANCE_ID", "voice-b")
    monkeypatch.setenv("HOME_BEEBOX_BUSINESS_TOKEN", "token-b")
    voice.block = None
    voice.calls.clear()
    if deny_read:
        voice.manifest["instance_id"] = "wrong"

    async def respond(request):
        if request.url.port == 31416:
            return await content.respond(request)
        assert request.url.port == 31415 and request.method == "GET"
        return await voice.respond(request)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    with managed() as client:
        if deny_read:
            assert finish(client, beer, run, "waiting")["reason"] == "node_unverified"
            assert not any(path.startswith("/v1/jobs") for path in voice.calls)
        else:
            _, files = finish(client, beer, run)
            assert files["transcript.md"] == voice.exports["md"][1].encode()
            assert voice.calls.count("/v1/jobs/job-42") == 1
        rows = client.get(ADMIN, headers=bearer(admin)).json()["connections"]
        [old] = [item for item in rows if item["node"] == "beebox_drain"]
        assert old["bound_jobs"] == 0 and old["waiting"] == int(deny_read)
