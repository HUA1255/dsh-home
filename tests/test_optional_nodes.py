"""节点独立启用、旧任务暂停与重启恢复。"""

from dataclasses import replace

import pytest

from home_service.config import Settings

from .conftest import AUTH, KEY, settled, upload, wait_for
from .fake_beebox import TOKEN
from .fake_brew import TOKEN as BREW_TOKEN
from .test_brew import base_env
from .test_summary import fake_brew, start_home, summary_settings  # noqa: F401


@pytest.mark.parametrize("speech,content", [(False, False), (True, False), (False, True), (True, True)])
def test_only_configured_nodes_are_probed(monkeypatch, tmp_path, fake_beebox, fake_brew, speech, content):
    base_env(monkeypatch, tmp_path, HOME_ACCESS_KEY=KEY,
             HOME_BEEBOX_BASE_URL="http://speech/" if speech else "",
             HOME_BEEBOX_TOKEN=TOKEN if speech else "",
             HOME_BREW_BASE_URL="http://content/" if content else "",
             HOME_BREW_TOKEN=BREW_TOKEN if content else "")
    with start_home(Settings.from_env(), fake_beebox, fake_brew) as client:
        assert client.get("/health").status_code == 401
        machines = client.get("/health", headers=AUTH).json()["machines"]
        assert machines["mac_mini"]["online"]
        assert machines["windows"]["online"] is speech
        assert machines["brew"]["online"] is content
        if not speech:
            assert machines["windows"] == {"configured": False, "online": False}
    # 默认开启的登录检查只在有语音节点时启动，另一次来自 /health。
    assert fake_beebox.count("GET", "/v1/health") == (2 if speech else 0)
    assert fake_brew.count("GET", "/v1/health") == (1 if content else 0)


@pytest.mark.parametrize("url,token", [("http://speech", ""), ("", "token"), ("http://speech/v1", "token")])
def test_partial_or_invalid_speech_configuration_is_rejected(monkeypatch, tmp_path, url, token):
    base_env(monkeypatch, tmp_path, HOME_BEEBOX_BASE_URL=url, HOME_BEEBOX_TOKEN=token)
    with pytest.raises((RuntimeError, ValueError), match="HOME_BEEBOX_BASE_URL"):
        Settings.from_env()


def without_speech(settings):
    return replace(settings, beebox_base_url="", beebox_token="")


VIDEO = "https://www.zhihu.com/zvideo/123"
REQUEST = {"url": VIDEO, "request_id": "request-130"}


def test_new_speech_tasks_are_rejected_without_writing_files_or_reserving_ids(settings, fake_beebox, fake_brew):
    with start_home(without_speech(settings), fake_beebox, fake_brew) as client:
        for response in (
            client.post("/recordings", headers=AUTH, files={"file": ("test.m4a", b"test")}),
            client.post("/links", headers=AUTH, json=REQUEST),
            client.post("/videos", headers=AUTH, json={"url": VIDEO}),
        ):
            assert response.status_code == 503
            assert response.json()["error_code"] == "BEEBOX_NOT_CONFIGURED"
        assert client.get("/links/requests/request-130", headers=AUTH).status_code == 404
        assert client.get("/recordings", headers=AUTH).json()["recordings"] == []
    assert list(settings.originals_dir.iterdir()) == []


def test_paused_video_is_replayable_and_resumes_the_same_job(settings, fake_beebox, fake_brew):
    fake_beebox.hold = True
    with start_home(settings, fake_beebox, fake_brew) as client:
        rec_id = client.post("/links", headers=AUTH, json=REQUEST).json()["id"]
        before = wait_for(client, rec_id, lambda r: r["job_status"] == "queued")
    fake_beebox.hold = False

    with start_home(without_speech(settings), fake_beebox, fake_brew) as client:
        replay = client.post("/links", headers=AUTH, json=REQUEST)
        assert replay.status_code == 200
        paused = replay.json()
        assert paused["id"] == rec_id and paused["steps"] == before["steps"]
        assert paused["status"] == "processing" and paused["error_code"] == "BEEBOX_NOT_CONFIGURED"
        assert client.get("/recordings", headers=AUTH).json()["recordings"][0]["error"] == paused["error"]
        assert client.post(f"/recordings/{rec_id}/stored", headers=AUTH).status_code == 409

    with start_home(settings, fake_beebox, fake_brew) as client:
        ready = wait_for(client, rec_id, settled)
        assert ready["status"] == "ready" and ready["error_code"] is None
        assert len(fake_beebox.sources) == 1


def test_ready_transcript_can_be_confirmed_without_beebox(settings, fake_beebox, fake_brew):
    with start_home(settings, fake_beebox, fake_brew) as client:
        rec_id = upload(client)
        wait_for(client, rec_id, settled)

    with start_home(without_speech(settings), fake_beebox, fake_brew) as client:
        path = f"/recordings/{rec_id}"
        assert client.get(f"{path}/transcript", headers=AUTH).json()["markdown"]
        assert client.post(f"{path}/stored", headers=AUTH).json()["status"] == "stored"


def test_content_only_processes_images_but_pauses_resolved_video(summary_settings, fake_beebox, fake_brew):
    from .fake_brew import NOTE_URL, resolve_reply

    fake_brew.resolve_replies = [resolve_reply(kind="image"), resolve_reply(kind="video")]
    with start_home(without_speech(summary_settings), fake_beebox, fake_brew) as client:
        note = client.post("/links", headers=AUTH, json={"url": NOTE_URL}).json()
        assert wait_for(client, note["id"], settled)["status"] == "ready"
        video = client.post("/links", headers=AUTH, json={"url": NOTE_URL}).json()
        paused = wait_for(client, video["id"], lambda r: r["error_code"])
        assert paused["status"] == "processing" and paused["error_code"] == "BEEBOX_NOT_CONFIGURED"
        assert fake_beebox.requests == []

    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        assert wait_for(client, video["id"], settled)["status"] == "ready"
        assert len(fake_brew.resolved) == 2


def test_retry_without_required_node_keeps_failure(summary_settings, fake_beebox, fake_brew):
    fake_brew.script = ["failed"]
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        rec_id = upload(client)
        failure = wait_for(client, rec_id, settled)
        assert failure["status"] == "failed"

    path = f"/recordings/{rec_id}"
    with start_home(replace(summary_settings, brew_base_url="", brew_token=""), fake_beebox, fake_brew) as client:
        response = client.post(f"{path}/retry", headers=AUTH)
        assert response.status_code == 503 and response.json()["error_code"] == "BREW_NOT_CONFIGURED"
        assert client.get(path, headers=AUTH).json() == failure

    fake_brew.script = ["succeeded"]
    with start_home(without_speech(summary_settings), fake_beebox, fake_brew) as client:
        assert client.post(f"{path}/retry", headers=AUTH).status_code == 202
        assert wait_for(client, rec_id, settled)["summary"]


@pytest.mark.parametrize("with_summary", [True, False])
def test_restart_does_not_drop_or_add_summary_to_accepted_recording(summary_settings, fake_beebox, fake_brew,
                                                                  with_summary):
    transcription = replace(summary_settings, brew_base_url="", brew_token="")
    original, changed = (summary_settings, transcription) if with_summary else (transcription, summary_settings)
    fake_beebox.hold = True
    with start_home(original, fake_beebox, fake_brew) as client:
        rec_id = upload(client)
        before = wait_for(client, rec_id, lambda r: r["job_status"] == "queued")
    fake_beebox.hold = False

    with start_home(changed, fake_beebox, fake_brew) as client:
        if with_summary:
            paused = client.get(f"/recordings/{rec_id}", headers=AUTH).json()
            assert paused["error_code"] == "BREW_NOT_CONFIGURED" and paused["steps"] == before["steps"]
            assert client.get(f"/recordings/{rec_id}/transcript", headers=AUTH).status_code == 409
        else:
            result = wait_for(client, rec_id, settled)
            assert result["status"] == "ready" and result["summary"] is None
        assert fake_brew.requests == []

    with start_home(original, fake_beebox, fake_brew) as client:
        assert bool(wait_for(client, rec_id, settled)["summary"]) is with_summary
        assert len(fake_beebox.sources) == 1


@pytest.mark.parametrize("summary_step", ["pending", "running"])
@pytest.mark.parametrize("brew_on_upgrade", [True, False])
def test_upgrade_requires_explicit_summary_for_ambiguous_recording(
    summary_settings, fake_beebox, fake_brew, summary_step, brew_on_upgrade,
):
    import json
    import sqlite3

    from .test_summary import make_old_db

    # 旧版纯转写也先写 running 再调用 no_summary。模拟在写 running 前后断电。
    make_old_db(summary_settings.db_path)
    steps = {"upload": "done", "queue": "done", "transcribe": "done", "summarize": summary_step, "store": "pending"}
    db = sqlite3.connect(summary_settings.db_path)
    db.execute("UPDATE recordings SET steps=?, summary=NULL", (json.dumps(steps),))
    db.commit()
    db.close()

    path = "/recordings/old-1"
    initial = summary_settings if brew_on_upgrade else replace(summary_settings, brew_base_url="", brew_token="")
    with start_home(initial, fake_beebox, fake_brew) as client:
        rec = wait_for(client, "old-1", lambda r: r["error_code"] or settled(r))
        assert rec["status"] == "ready" and rec["summary"] is None
        assert client.get(f"{path}/transcript", headers=AUTH).json()["markdown"]

    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        assert client.get(path, headers=AUTH).json()["summary"] is None
        assert fake_brew.requests == []
        response = client.post(f"{path}/resummarize", headers=AUTH, json={"type": "会议"})
        assert response.status_code == 200 and response.json()["summary"]
        assert len(fake_brew.submitted) == 1


def test_missing_brew_pauses_retry_before_resolution(summary_settings, fake_beebox, fake_brew):
    from .fake_brew import NOTE_URL

    fake_brew.resolve_error = (503, "DOWNLOAD_TIMEOUT")
    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        rec_id = client.post("/links", headers=AUTH, json={"url": NOTE_URL}).json()["id"]
        before = wait_for(client, rec_id, settled)
        assert before["status"] == "failed"

    with start_home(replace(summary_settings, brew_base_url="", brew_token=""), fake_beebox, fake_brew) as client:
        path = f"/recordings/{rec_id}"
        response = client.post(f"{path}/retry", headers=AUTH)
        assert response.status_code == 503 and response.json()["error_code"] == "BREW_NOT_CONFIGURED"
        assert client.get(path, headers=AUTH).json() == before


@pytest.mark.parametrize("change", [{"beebox_token": ""}, {"beebox_base_url": ""}, {"brew_token": " "}])
def test_direct_settings_cannot_enable_nodes_with_partial_credentials(summary_settings, change):
    with pytest.raises(RuntimeError, match="HOME_(BEEBOX|BREW)_BASE_URL"):
        replace(summary_settings, **change)


def test_upgrade_pauses_unresolved_link_without_brew(summary_settings, fake_beebox, fake_brew):
    import sqlite3

    from .fake_brew import NOTE_URL
    from .test_summary import make_old_db

    make_old_db(summary_settings.db_path)
    db = sqlite3.connect(summary_settings.db_path)
    db.execute("ALTER TABLE recordings ADD COLUMN source_url TEXT")
    db.execute("UPDATE recordings SET source_url=?, steps=?, summary=NULL, transcript_md=NULL, transcript_srt=NULL",
               (NOTE_URL, '{"upload":"done","resolve":"running"}'))
    db.commit()
    db.close()

    with start_home(replace(summary_settings, brew_base_url="", brew_token=""), fake_beebox, fake_brew) as client:
        paused = client.get("/recordings/old-1", headers=AUTH).json()
        assert paused["status"] == "processing" and paused["error_code"] == "BREW_NOT_CONFIGURED"
        assert fake_brew.requests == []

    with start_home(summary_settings, fake_beebox, fake_brew) as client:
        assert wait_for(client, "old-1", settled)["summary"]
        assert fake_brew.resolved == [NOTE_URL]
