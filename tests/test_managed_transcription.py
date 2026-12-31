"""只接临时 HTTPS 服务和隔离的 BeeBox 业务接口。"""

import asyncio
import json
import time

import httpx
import pytest

from .test_catalog import ADMIN, CATALOG, admin, approve_voice, beer, change, identities, managed
from .test_inbox import confirm, lookup, submit, upload


class Voice:
    authorization = "Bearer scoped-token"

    def __init__(self):
        self.calls = []
        self.mode_headers = {}
        self.errors = {}
        self.unavailable = None
        self.unavailable_at = []
        self.job_fields = {}
        self.result = {
            "text": "hello",
            "segments": [{"id": 1, "start": 0.0, "end": 1.0, "speaker": None, "text": "hello", "paragraph": 1}],
            "paragraphs": [{"index": 1, "start": 0.0, "end": 1.0, "speaker": None,
                            "text": "hello", "segment_ids": [1]}],
            "speakers": [],
        }
        self.exports = {
            "md": ("text/markdown; charset=utf-8", "# audio\n\n## `00:00:00`\n\nhello\n"),
            "srt": ("application/x-subrip; charset=utf-8", "1\n00:00:00,000 --> 00:00:01,000\nhello\n"),
        }
        self.block = self.timeout = None
        self.admin = False
        self.paused = False
        self.status = "running"
        self.source = {"type": "file", "file_id": "file-18"}
        self.capability = {
            "id": "speech.transcribe", "major": 1, "binding": "beebox.transcription.v1",
            "accepts": ["audio.file", "media.direct", "media.link"], "execution": "job",
            "produces": ["transcript.md", "subtitles.srt", "transcript.txt"], "ready": True,
            "limits": {"max_parallel": 1, "max_upload_bytes": 1000000}, "data_use": ["node_local"],
        }
        self.manifest = {"document": "node.manifest", "protocol": 1, "instance_id": "voice-a",
                         "product": "beebox", "product_version": "1.0.5", "revision": 7,
                         "capabilities": [self.capability]}

    async def respond(self, request):
        assert request.url.host == "127.0.0.1"
        assert request.headers.get("authorization") == self.authorization
        path = request.url.path
        self.calls.append(path)
        if path == self.unavailable:
            self.unavailable_at.append(time.time())
            return httpx.Response(503)
        if path in self.errors:
            return httpx.Response(self.errors.pop(path))
        if path == self.timeout:
            self.timeout = None
            raise httpx.ReadTimeout("synthetic")
        while path == self.block:
            await asyncio.sleep(.01)
        if path == "/v1/health":
            return httpx.Response(200, json={"online": True, "ready": True, "queue": {"paused": self.paused}})
        if path == "/v1/models":
            if not self.authorization:
                return httpx.Response(401, json={"stage": "auth", "error_code": "AUTH_REQUIRED"})
            if self.admin:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(403, json={"error_code": "AUTH_ADMIN_REQUIRED"})
        if path == "/v1/capabilities":
            return httpx.Response(200, json=self.manifest, headers=self.mode_headers)
        if path == "/v1/files":
            assert request.method == "POST" and b"original" in request.content and b"audio.wav" in request.content
            return httpx.Response(201, json={"id": "file-18", "size_bytes": 8,
                                 "sha256": "0682c5f2076f099c34cfdd15a9e063849ed437a49677e6fcc5b4198c76575be5"})
        job = {"id": "job-42", "kind": "transcription", "status": self.status, "source": self.source,
               "retryable": self.status == "failed"}
        if path == "/v1/jobs":
            assert json.loads(request.content) == {"kind": "transcription", "source": self.source}
            return httpx.Response(201, json=job)
        if path in ("/v1/jobs/job-42", "/v1/jobs/job-42/retry"):
            return httpx.Response(200, json=job | self.job_fields)
        if path == "/v1/jobs/job-42/result":
            return httpx.Response(200, json={**self.result, "job_id": "job-42", "status": "succeeded",
                                             "source": self.source})
        if path.startswith("/v1/jobs/job-42/exports/"):
            media_type, text = self.exports[path.rsplit("/", 1)[1]]
            return httpx.Response(200, headers={"Content-Type": media_type}, text=text)
        raise AssertionError(path)


@pytest.fixture
def voice(identities, monkeypatch):
    for key in ("HOME_MANAGED_NOTIFY_ENABLED", "HOME_NOTIFY_TOKEN", "HOME_NOTIFY_URL"):
        monkeypatch.delenv(key, raising=False)
    node = Voice()
    monkeypatch.setenv("HOME_BEEBOX_BASE_URL", "http://127.0.0.1:31415")
    monkeypatch.setenv("HOME_BEEBOX_INSTANCE_ID", "voice-a")
    monkeypatch.setenv("HOME_BEEBOX_BUSINESS_TOKEN", "scoped-token")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(node.respond))
    return node


def test_only_verified_scoped_instance_can_publish_an_offer(voice, admin, beer):
    with managed() as client:
        change(client, admin, "add", 0)
        voice.admin = True
        assert change(client, admin, "test", 1)["health"] == "failed"
        voice.admin = False
        voice.manifest["instance_id"] = "voice-b"
        assert change(client, admin, "test", 2)["health"] == "failed"
        change(client, admin, "approve", 3, status=409)
        voice.manifest["instance_id"] = "voice-a"
        assert change(client, admin, "test", 3)["health"] == "healthy"
        change(client, admin, "approve", 4)
        assert client.get(CATALOG, headers=beer).json()["operations"] == []
        change(client, admin, "grant", 5, app="beer", target="work")
        [op] = client.get(CATALOG, headers=beer).json()["operations"]
        assert op["state"] == "ready" and op["input"]["max_bytes"] == 1000000
        assert op["required_outputs"] == ["transcript.md"] and op["delivery_targets"] == ["work"]
        assert "voice-a" not in str(op) and "scoped-token" not in str(op)


def test_home_admin_cannot_be_misconfigured_as_node_credential(voice, admin, monkeypatch):
    monkeypatch.setenv("HOME_BEEBOX_BUSINESS_TOKEN", admin)
    with managed() as client:
        change(client, admin, "add", 0, status=409)
        assert not voice.calls


def intent(client, beer):
    [offer] = client.get(CATALOG, headers=beer).json()["operations"]
    return {"operation": "audio.transcribe", "major": 1, "offer_revision": offer["offer_revision"],
            "input": {"kind": "audio.file", "format": "wav", "bytes": 8,
                      "sha256": "0682c5f2076f099c34cfdd15a9e063849ed437a49677e6fcc5b4198c76575be5"},
            "options": {"subtitles": True}, "delivery_target": "work"}


def test_audio_approval_is_explicit_and_bound_to_current_offer(voice, admin, beer):
    with managed() as client:
        approve_voice(client, admin)
        form = intent(client, beer)
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert plan["outputs"] == ["transcript.md", "subtitles.srt"]
        assert plan["disclosures"] == [{"material": "audio", "destination": "家庭语音服务"}]
        assert upload(client, beer, plan).status_code == 403
        for field in ({"bytes": 1000001}, {"kind": "file"}, {"format": "../wav"}):
            invalid = form | {"input": form["input"] | field}
            assert client.post("/v1/plans", headers=beer, json=invalid).status_code == 400
        assert confirm(client, beer, plan).status_code == 200
        change(client, admin, "pause", 4)
        assert upload(client, beer, plan).status_code == 409
        change(client, admin, "approve", 5)
        assert upload(client, beer, plan).status_code == 409
        assert "/v1/files" not in voice.calls


def prepare(client, admin, beer, *, include_archive=False):
    approve_voice(client, admin)
    if include_archive:
        change(client, admin, "grant", 4, app="beer", target="archive")
    form = intent(client, beer)
    plan = client.post("/v1/plans", headers=beer, json=form).json()
    assert confirm(client, beer, plan).status_code == 200
    file = upload(client, beer, plan).json()
    assert lookup(client, beer) == [file]
    return form | {"plan_id": plan["plan_id"], "input": file, "request_id": "r1"}


def test_single_acceptance_and_owner_scope_across_concurrent_replay(voice, admin, beer, identities):
    from concurrent.futures import ThreadPoolExecutor
    from .conftest import bearer

    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        form = prepare(client, admin, beer)
        with ThreadPoolExecutor(4) as pool:
            responses = list(pool.map(lambda _: submit(client, beer, form), range(4)))
        assert all(r.status_code == 202 for r in responses)
        [run] = lookup(client, beer, "runs", "r1")
        assert all(r.json()["run_id"] == run["run_id"] for r in responses)
        assert run["status"] != "succeeded"
        assert submit(client, beer, form, options={"subtitles": False}).status_code == 409
        assert lookup(client, other, "runs", "r1") == []
        for unauthorized in [other, bearer(admin)]:
            assert client.get(run["status_url"], headers=unauthorized).status_code == 403
        change(client, admin, "pause", 4)
        assert submit(client, beer, form).json()["run_id"] == run["run_id"]


def until(client, beer, run, check):
    deadline = time.monotonic() + 6
    while True:
        response = client.get(run["status_url"], headers=beer)
        result = response.json()
        if check(result):
            return result
        assert time.monotonic() < deadline, result
        time.sleep(.03)


def test_resume_known_job_after_pause_and_restart_and_store_outputs_without_brew(voice, admin, beer, identities):
    with managed() as client:
        form = prepare(client, admin, beer)
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda _: "/v1/jobs/job-42" in voice.calls)
        change(client, admin, "pause", 4)
    voice.status = "succeeded"
    with managed() as restarted:
        until(restarted, beer, run, lambda r: r["status"] == "succeeded")
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1
        from .test_delivery import ack, claim, listed, result
        import hashlib

        [delivery] = listed(restarted, beer)
        assert delivery["status"] == "pending"
        manifest = claim(restarted, beer, delivery).json()
        assert manifest == result(restarted, beer, run).json()
        assert manifest["source"] == {"kind": "audio.file", **form["input"]}
        assert manifest["missing"] == []
        assert [item["role"] for item in manifest["artifacts"]] == ["transcript.md", "subtitles.srt"]
        for item, fmt in zip(manifest["artifacts"], ("md", "srt")):
            media_type, text = voice.exports[fmt]
            download = restarted.get("/v1/artifacts/" + item["id"] + "/content", headers=beer)
            assert download.content == text.encode()
            assert item["bytes"] == len(download.content)
            assert item["sha256"] == hashlib.sha256(download.content).hexdigest()
            assert item["media_type"] == media_type.split(";")[0]
            assert download.headers["content-type"].split(";")[0] == item["media_type"]
        receipt = ack(restarted, beer, manifest).json()
        assert receipt["receipt_id"]
    with managed() as recovered:
        assert ack(recovered, beer, manifest).json() == receipt
        assert result(recovered, beer, run).json() == manifest
        assert listed(recovered, beer)[0]["status"] == "acknowledged"
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("blocked", ["/v1/files", "/v1/jobs"])
def test_crash_without_remote_id_never_resubmits(voice, admin, beer, blocked):
    voice.block = blocked
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: blocked in voice.calls)
    voice.block = None
    with managed() as restarted:
        unknown = until(restarted, beer, run, lambda r: r["status"] == "waiting")
        assert unknown["reason"] == "submission_unknown" and not unknown["retryable"]
        assert restarted.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 409
        assert voice.calls.count(blocked) == 1


def test_retry_failed_attempt_only_once_and_only_with_current_grant(voice, admin, beer, identities):
    from .conftest import bearer

    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    voice.status = "failed"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        failed = until(client, beer, run, lambda r: r["status"] not in ("queued", "running"))
        assert failed["status"] == "failed" and failed["retryable"]
        url = run["status_url"] + "/retry"
        for invalid in (other, bearer(admin)):
            assert client.post(url, headers=invalid, json={"attempt": 1}).status_code == 403
        assert client.post(url, headers=beer, json={"attempt": 1}).status_code == 202
        assert client.post(url, headers=beer, json={"attempt": 1}).status_code == 409
        again = until(client, beer, run, lambda r: r["status"] == "failed")
        assert again["attempt"] == 2
        change(client, admin, "revoke", 4, app="beer", target="work")
        assert client.post(url, headers=beer, json={"attempt": 2}).status_code == 403
        assert voice.calls.count("/v1/jobs/job-42/retry") == 1
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("blocked", ["/v1/files", "/v1/jobs", "/v1/jobs/job-42"])
def test_cancellation_stops_next_step_without_admin_or_claiming_remote_success(
        voice, admin, beer, blocked, identities):
    from .conftest import bearer

    voice.block = blocked
    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: blocked in voice.calls)
        url = run["status_url"] + "/cancel"
        for invalid in (other, bearer(admin)):
            assert client.post(url, headers=invalid).status_code == 403
        result = client.post(url, headers=beer).json()
        voice.block = None
        assert result["cancel_requested_at"]
        if blocked == "/v1/files":
            assert result["status"] == "cancelled" and result["reason"] == "upload_may_have_completed"
        else:
            assert result["status"] == "waiting" and result["reason"] == "remote_cancel_unavailable"
        time.sleep(.3)
        assert client.post(url, headers=beer).json() == result
        assert client.get(run["status_url"], headers=beer).json() == result
        if blocked == "/v1/files":
            assert "/v1/jobs" not in voice.calls
        assert all(not path.endswith(("/cancel", "/retry", "/result")) for path in voice.calls)


@pytest.mark.parametrize("change_to", ["admin", "replacement", "bad_manifest", "queue_paused", "not_ready"])
def test_rechecks_node_before_first_dispatch(voice, admin, beer, change_to):
    with managed() as client:
        form = prepare(client, admin, beer)
        if change_to == "admin":
            voice.admin = True
        elif change_to == "replacement":
            voice.manifest["instance_id"] = "voice-b"
        elif change_to == "bad_manifest":
            voice.manifest["protocol"] = True
        elif change_to == "queue_paused":
            voice.paused = True
        else:
            voice.capability["ready"] = False
        run = submit(client, beer, form).json()
        result = until(client, beer, run, lambda r: r["status"] in ("waiting", "failed") or "/v1/files" in voice.calls)
        assert "/v1/files" not in voice.calls
        assert result["reason"] == "node_unverified"


def test_temporary_poll_failure_recovers_by_reading_same_id(voice, admin, beer):
    voice.status = "succeeded"
    voice.timeout = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        final = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert final["status"] == "succeeded"
        assert voice.calls.count("/v1/jobs/job-42") == 2
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("targets", ["[", '{"work": true}', '"work"', '["work", null]'])
def test_invalid_device_grant_prevents_upload(voice, admin, beer, identities, targets):
    from .conftest import bearer

    with managed() as client:
        form = prepare(client, admin, beer)
        voice.calls.clear()
        voice.block = CATALOG
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda _: CATALOG in voice.calls)
        with identities.transaction() as db:
            db.execute("UPDATE home_devices SET targets=?", (targets,))
        voice.block = None
        # 设备授权已损坏，改由管理员核对停止原因。
        deadline = time.monotonic() + 3
        while True:
            [entry] = client.get("/admin/v1/runs", headers=bearer(admin)).json()["runs"]
            if entry["status"] != "queued":
                break
            assert time.monotonic() < deadline, entry
            time.sleep(.03)
        assert entry["status"] == "waiting" and entry["reason"] == "approval_required"
        assert "/v1/files" not in voice.calls and "/v1/jobs" not in voice.calls


def test_revoke_during_upload_stops_before_create_even_after_regrant(voice, admin, beer):
    voice.block = "/v1/files"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: "/v1/files" in voice.calls)
        change(client, admin, "revoke", 4, app="beer", target="work")
        change(client, admin, "grant", 5, app="beer", target="work")
        voice.block = None
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "approval_required" and "/v1/jobs" not in voice.calls


def test_lost_submission_reply_stays_unknown_and_does_not_retry(voice, admin, beer):
    voice.timeout = "/v1/jobs"
    with managed() as client:
        form = prepare(client, admin, beer)
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda r: r.get("reason") == "submission_unknown")
    with managed() as restarted:
        assert submit(restarted, beer, form).json()["reason"] == "submission_unknown"
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


def test_changed_instance_does_not_continue_an_already_known_job(voice, admin, beer):
    voice.block = "/v1/jobs/job-42"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda _: voice.block in voice.calls)
    voice.block = None
    voice.manifest["instance_id"] = "voice-b"
    with managed() as restarted:
        stopped = until(restarted, beer, run, lambda r: r["status"] == "waiting")
        assert stopped["reason"] == "node_unverified"
        assert voice.calls.count("/v1/jobs/job-42") == voice.calls.count("/v1/files") == 1


def test_unrequested_optional_subtitles_are_not_fetched(voice, admin, beer, identities):
    voice.status = "succeeded"
    with managed() as client:
        approve_voice(client, admin)
        form = intent(client, beer) | {"options": {}}
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert plan["outputs"] == ["transcript.md"]
        assert confirm(client, beer, plan).status_code == 200
        file = upload(client, beer, plan).json()
        run = submit(client, beer, form | {"plan_id": plan["plan_id"], "input": file, "request_id": "r1"}).json()
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert "/v1/jobs/job-42/exports/srt" not in voice.calls
        manifest = client.get(run["status_url"] + "/result", headers=beer).json()
        assert manifest["missing"] == []
        assert [a["role"] for a in manifest["artifacts"]] == ["transcript.md"]


def test_missing_optional_subtitles_do_not_require_reexporting_transcript(voice, admin, beer):
    voice.status = "succeeded"
    voice.timeout = "/v1/jobs/job-42/exports/srt"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        final = until(client, beer, run, lambda r: r["status"] == "succeeded")
        assert final["missing"] == ["subtitles.srt"]
        manifest = client.get(run["status_url"] + "/result", headers=beer).json()
        assert manifest["missing"] == ["subtitles.srt"]
        assert [a["role"] for a in manifest["artifacts"]] == ["transcript.md"]
        assert voice.calls.count("/v1/jobs/job-42/exports/md") == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_shared_node_token_prevents_either_probe(voice, monkeypatch, admin, legacy):
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_TOKEN", " scoped-token ")
    if legacy:
        monkeypatch.delenv("HOME_BEEBOX_INSTANCE_ID")
        monkeypatch.delenv("HOME_BEEBOX_BUSINESS_TOKEN")
        monkeypatch.setenv("HOME_BEEBOX_TOKEN", "scoped-token")
    with managed() as client:
        for node in ("beebox", "brew"):
            change(client, admin, "add", 0, node=node, status=409)
            change(client, admin, "test", 0, node=node, status=409)
        assert not voice.calls


@pytest.mark.parametrize("during_upload", ["stale", "other_target", "pause"])
def test_dispatch_requires_original_grant_and_live_check_after_upload(
        voice, admin, identities, monkeypatch, during_upload):
    from .conftest import bearer

    beer = bearer(identities.approve_device(admin, app="beer", targets=["work", "archive"]))
    voice.status = "succeeded"
    voice.block = "/v1/files"
    with managed() as client:
        form = prepare(client, admin, beer, include_archive=True)
        old_offer = intent(client, beer)
        run = submit(client, beer, form).json()
        until(client, beer, run, lambda _: "/v1/files" in voice.calls)
        if during_upload == "stale":
            later = time.time() + 95
            monkeypatch.setattr(time, "time", lambda: later)
            [offer] = client.get(CATALOG, headers=beer).json()["operations"]
            assert offer["reason"] == "node_unavailable"
        elif during_upload == "other_target":
            change(client, admin, "revoke", 5, app="beer", target="archive")
        else:
            change(client, admin, "pause", 5)
        assert client.post("/v1/plans", headers=beer, json=old_offer).status_code == 409
        voice.block = None
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        if during_upload == "pause":
            assert result["reason"] == "approval_required" and "/v1/jobs" not in voice.calls
        else:
            assert result["status"] == "succeeded"
            assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("suffix, status", [("", 503), ("/result", 429), ("/exports/md", 502), ("", 403)])
def test_read_errors_retry_only_temporary_failures_for_same_job(voice, admin, beer, suffix, status):
    voice.status = "succeeded"
    path = "/v1/jobs/job-42" + suffix
    voice.errors[path] = status
    with managed() as client:
        form = prepare(client, admin, beer)
        if status == 403:
            other = intent(client, beer)
            plan = client.post("/v1/plans", headers=beer, json=other).json()
            assert confirm(client, beer, plan).status_code == 200
            file = upload(client, beer, plan, request_id="upload-second").json()
            second = other | {"plan_id": plan["plan_id"], "input": file, "request_id": "second"}
        run = submit(client, beer, form).json()
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        if status == 403:
            assert result["reason"] == "node_unverified"
            assert voice.calls.count(path) == 1
            assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
            assert client.post("/v1/plans", headers=beer, json=other).status_code == 409
            assert submit(client, beer, second).status_code == 409
        else:
            assert result["status"] == "succeeded"
            assert voice.calls.count(path) == 2
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1
        assert "/v1/jobs/job-42/retry" not in voice.calls


@pytest.mark.parametrize("timeout", ["/v1/health", "/v1/jobs/job-42", "/v1/jobs/job-42/retry"])
def test_retry_timeout_preserves_intent_only_until_dispatch(voice, admin, beer, timeout):
    voice.status = "failed"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "failed")
        voice.timeout = timeout
        retry = client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1})
        assert retry.status_code == 202
        result = until(client, beer, run, lambda r: r["status"] in ("failed", "waiting"))
        assert result["attempt"] == 2 and result["status"] == "failed"
        assert voice.calls.count("/v1/jobs/job-42/retry") == 1
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("fields", [{"retryable": "true"}, {"status": "done"}])
def test_malformed_remote_job_is_not_a_verified_failure(voice, admin, beer, fields):
    voice.status = "failed"
    voice.job_fields = fields
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] not in ("queued", "running"))
        assert result["status"] == "waiting" and result["reason"] == "node_unverified"
        assert not result["retryable"]


def test_no_segments_cannot_deliver_title_only_even_with_task_text(voice, admin, beer):
    voice.status = "succeeded"
    voice.result.update(paragraphs=[], segments=[])
    voice.exports["md"] = ("text/markdown", "# audio\n")
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert result["status"] == "waiting" and result["reason"] == "node_unverified"


@pytest.mark.parametrize("segments", [
    [],
    [{"id": 1, "start": 0.0, "end": 1.0, "text": "  "}],
    [{"id": 1, "start": 0.0, "end": 1.0, "text": "different"}],
])
def test_paragraphs_require_consistent_segments(voice, admin, beer, segments):
    voice.status = "succeeded"
    voice.result["segments"] = segments
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert result["status"] == "waiting" and result["reason"] == "node_unverified"


@pytest.mark.parametrize("task_text, expected", [
    ("测试 Beer。Hello, world!", "succeeded"),
    ("测试 Beer。Hello, wrong!", "waiting"),
])
def test_all_exported_paragraphs_must_match_task_text(voice, admin, beer, task_text, expected):
    voice.status = "succeeded"
    voice.result.update(
        text=task_text,
        segments=[
            {"id": 3, "start": 0.125, "end": 1.4, "text": "测试", "speaker": "1", "paragraph": 1},
            {"id": 4, "start": 1.5, "end": 2.9, "text": "Beer。", "speaker": "1", "paragraph": 1},
            {"id": 5, "start": 63.5, "end": 65.2, "text": "Hello,world!", "speaker": "小李", "paragraph": 2},
        ],
        paragraphs=[
            {"index": 1, "start": 0.125, "end": 2.9, "speaker": "1", "text": "测试 Beer。", "segment_ids": [3, 4]},
            {"index": 2, "start": 63.5, "end": 65.2, "speaker": "小李", "text": "Hello,world!", "segment_ids": [5]},
        ],
    )
    voice.exports["md"] = ("text/markdown; charset=utf-8",
                           "# audio\n\n## `00:00:00` 说话人 1\n\n测试 Beer。\n\n## `00:01:03` 小李\n\nHello,world!\n")
    voice.exports["srt"] = ("application/x-subrip; charset=utf-8",
                            "1\n00:00:00,125 --> 00:00:01,400\n说话人 1: 测试\n\n"
                            "2\n00:00:01,500 --> 00:00:02,900\n说话人 1: Beer。\n\n"
                            "3\n00:01:03,500 --> 00:01:05,200\n小李: Hello,world!\n")
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        assert result["status"] == expected
        if expected == "succeeded":
            assert not result.get("missing")
        else:
            assert result["reason"] == "node_unverified"


@pytest.mark.parametrize("fmt, media_type, content", [
    ("md", "text/markdown", "# hello\n"),
    ("md", "text/markdown", "# audio\n\n## `00:00:00` hello\n\n  \n"),
    ("md", "text/markdown", "# audio\n\n## `00:00:00`\n\nhello world\n"),
    ("md", "text/html", "# audio\n\n## `00:00:00`\n\nhello\n"),
    ("md", "text/markdown", "<html>gateway error</html>"),
    ("md", "application/json", '{"error":"offline"}'),
    ("srt", "application/x-subrip", "1\n00:00:00,000 --> 00:00:01,000\ndifferent\n"),
    ("srt", "application/json", "1\n00:00:00,000 --> 00:00:01,000\nhello\n"),
    ("srt", "application/x-subrip", '{"error":"offline"}'),
])
def test_export_requires_matching_type_and_format(voice, admin, beer, fmt, media_type, content):
    voice.status = "succeeded"
    voice.exports[fmt] = (media_type, content)
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        if fmt == "md":
            assert result["status"] == "waiting" and result["reason"] == "node_unverified"
        else:
            assert result["status"] == "succeeded" and result["missing"] == ["subtitles.srt"]


def test_persistent_unavailability_stops_after_four_rechecks(voice, admin, beer, monkeypatch):
    voice.unavailable = "/v1/jobs/job-42"
    now, started = time.time(), time.monotonic()
    monkeypatch.setattr(time, "time", lambda: now + 6 * (time.monotonic() - started))
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        result = until(client, beer, run, lambda r: r["status"] == "waiting")
        assert result["reason"] == "node_unverified" and len(voice.unavailable_at) == 5
        for start, end, delay in zip(voice.unavailable_at, voice.unavailable_at[1:], (1, 2, 4, 8)):
            assert end - start >= delay
        assert voice.calls.count("/v1/files") == voice.calls.count("/v1/jobs") == 1


@pytest.mark.parametrize("revoked", [False, True])
def test_retry_rechecks_live_node_but_requires_current_device_session(voice, admin, beer, identities, monkeypatch, revoked):
    voice.status = "failed"
    with managed() as client:
        run = submit(client, beer, prepare(client, admin, beer)).json()
        until(client, beer, run, lambda r: r["status"] == "failed")
        later = time.time() + 95
        monkeypatch.setattr(time, "time", lambda: later)
        if revoked:
            with identities.transaction() as db:
                db.execute("UPDATE home_devices SET expires_at=0")
        retry = client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1})
        if revoked:
            assert retry.status_code == 401
            assert "/v1/jobs/job-42/retry" not in voice.calls
        else:
            assert retry.status_code == 202
            until(client, beer, run, lambda r: r["status"] == "failed" and r["attempt"] == 2)
            assert voice.calls.count("/v1/jobs/job-42/retry") == 1


@pytest.mark.parametrize("path, status", [
    ("/v1/files", 401), ("/v1/jobs", 403), ("/v1/jobs/job-42/result", 401),
    ("/v1/jobs/job-42/exports/md", 403), ("/v1/jobs/job-42/exports/srt", 401),
])
def test_business_denied_stops_dispatch_even_when_optional(voice, admin, beer, path, status):
    voice.status = "succeeded"
    voice.errors[path] = status
    with managed() as client:
        form = prepare(client, admin, beer)
        prior = intent(client, beer)
        run = submit(client, beer, form).json()
        final = until(client, beer, run, lambda r: r["status"] in ("succeeded", "waiting"))
        if path.endswith("/srt"):
            assert final["status"] == "succeeded" and final["missing"] == ["subtitles.srt"]
        else:
            assert final["status"] == "waiting"
        assert client.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"
        assert client.post("/v1/plans", headers=beer, json=prior).status_code == 409
        assert voice.calls.count("/v1/files") == 1
        assert voice.calls.count("/v1/jobs") == int(path != "/v1/files")
    for _ in range(2):
        with managed() as restarted:
            assert restarted.get(CATALOG, headers=beer).json()["operations"][0]["state"] == "unavailable"


@pytest.mark.parametrize("action, denied", [("pause", 409), ("revoke", 403)])
def test_upload_lookup_survives_loss_of_submit_permission_only(voice, admin, beer, identities, action, denied):
    from .conftest import bearer

    other = bearer(identities.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        form = prepare(client, admin, beer)
        if action == "pause":
            change(client, admin, "pause", 4)
        else:
            change(client, admin, "revoke", 4, app="beer", target="work")
        url = "/v1/files?request_id=up-1"
        response = client.get(url, headers=beer)
        assert response.status_code == 200
        assert response.json() == {"files": [form["input"]]}
        assert lookup(client, other) == []
        assert upload(client, beer, form).status_code == denied
        assert submit(client, beer, form).status_code == 404
        assert "/v1/files" not in voice.calls
        device = client.get("/v1/identity", headers=beer).json()["device_id"]
        with identities.transaction() as db:
            db.execute("UPDATE home_devices SET targets='[]' WHERE device_id=?", (device,))
        assert client.get(url, headers=beer).status_code == 403
        assert client.post(f"/admin/v1/devices/{device}/revoke", headers=bearer(admin)).status_code == 200
        assert client.get(url, headers=beer).status_code == 401
