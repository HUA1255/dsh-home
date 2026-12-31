"""独立摘要与录音文件限制。材料、节点和模型均为合成数据。"""

import hashlib
import json

import httpx
import pytest

from home_service import inbox as inbox_module

from .conftest import bearer, business
from .test_catalog import CATALOG, admin, approve_voice, beer, change, identities, managed
from .test_inbox import confirm, lookup, submit
from .test_managed_transcription import intent, until, voice
from .test_minutes import MODEL, brew
from .test_video import contents, offered

NAME = "text.summarize"
BUNDLE = {"materials": [{"kind": "transcript", "content": "合成文字稿"}, {"kind": "ocr", "content": "图中文字"}],
          "background": {"title": "标题", "author": "作者"}}


@pytest.fixture
def writer(brew, monkeypatch):
    brew.update(bodies=[], type="视频", status="succeeded")

    async def respond(request):
        path = request.url.path
        if path == "/v1/permissions":
            return httpx.Response(403, json={"stage": "auth", "error_code": "AUTH_FORBIDDEN"})
        if path == "/v1/capabilities":
            return httpx.Response(200, json=brew["manifest"], headers=brew["headers"])
        job = {"id": "sum-1", "kind": "summary", "status": brew["status"], "retryable": brew["status"] == "failed",
               "error_code": brew.get("error")}
        if request.method == "POST":
            assert request.headers[MODEL] == "example/a"
            brew["writes"].append(path)
            if path == "/v1/jobs":
                brew["bodies"].append(json.loads(request.content))
                if brew.get("reject"):
                    return httpx.Response(412)
                return httpx.Response(201, json=job)
            brew["status"] = "succeeded"
            return httpx.Response(200, json=dict(job, status="queued", retryable=False))
        if path.endswith("/result"):
            return httpx.Response(200, json={"job_id": "sum-1", "kind": "summary", "status": "succeeded",
                                             "result": {"type": brew["type"], "markdown": "# 摘要"}})
        return httpx.Response(200, json=job)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return brew


def send(client, beer, plan, data, request_id="up-1"):
    return client.post("/v1/files", content=data, headers={
        **beer, "Content-Type": "application/octet-stream", "X-Plan-Id": plan["plan_id"], "X-Request-Id": request_id})


def setup(client, admin):
    change(client, admin, "add", 0, node="brew")
    change(client, admin, "test", 1, node="brew")
    change(client, admin, "approve", 2, node="brew", capabilities=[NAME])


def plan_for(client, beer, data, **options):
    body = dict(operation=NAME, major=1, offer_revision=offered(client, beer, NAME)["offer_revision"],
                delivery_target="work", options=options,
                input=dict(kind="material.bundle", bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
    return body, client.post("/v1/plans", headers=beer, json=body)


def start(client, admin, beer, data=None, **options):
    data = data or json.dumps(BUNDLE).encode()
    setup(client, admin)
    body, plan = plan_for(client, beer, data, **options)
    assert plan.status_code == 200, plan.text
    plan = plan.json()
    assert plan["disclosures"] == [{"material": "文字稿、正文、图片文字、标题和作者", "destination": "OpenCode Go / example/a"}]
    assert confirm(client, beer, plan).status_code == 200
    file = send(client, beer, plan, data)
    assert file.status_code == 201, file.text
    assert lookup(client, beer) == [file.json()]
    body.update(plan_id=plan["plan_id"], input=file.json(), request_id="one")
    response = submit(client, beer, body)
    assert response.status_code == 202, response.text
    assert submit(client, beer, body).json()["run_id"] == response.json()["run_id"]
    assert submit(client, beer, body, options={"type": "会议"}).status_code == 409
    return response.json()


@pytest.mark.parametrize("options", [{}, {"type": "视频"}])
def test_materials_background_and_actual_type_are_preserved(writer, admin, beer, options):
    with managed() as client:
        run = start(client, admin, beer, **options)
        until(client, beer, run, lambda r: r["status"] == "succeeded")
        result, files = contents(client, beer, run)
        assert files == {"summary.md": "# 摘要".encode()}
        assert result["source"]["kind"] == "material.bundle" and result["source"]["type"] == "视频"
    assert writer["bodies"] == [{"kind": "summary", "type": options.get("type"), **BUNDLE}]


@pytest.mark.parametrize("background,sent", [
    ({"title": "例会", "author": ""}, {"background": {"title": "例会"}}),
    ({"title": " ", "author": ""}, {}),
])
def test_blank_background_is_not_sent_to_node(writer, admin, beer, background, sent):
    with managed() as client:
        run = start(client, admin, beer, json.dumps(BUNDLE | {"background": background}).encode())
        until(client, beer, run, lambda r: r["status"] == "succeeded")
    assert writer["bodies"] == [{"kind": "summary", "type": None, "materials": BUNDLE["materials"], **sent}]


def test_large_material_is_not_limited_by_form_size(writer, admin, beer):
    text = "长" * 200_000
    with managed() as client:
        run = start(client, admin, beer, json.dumps({"materials": [{"kind": "transcript", "content": text}]}).encode())
        until(client, beer, run, lambda r: r["status"] == "succeeded")
    assert writer["bodies"][0]["materials"][0]["content"] == text


@pytest.mark.parametrize("data", [b"{}", b"text", b'{"materials":[]}', b'{"materials":[{"kind":"text","content":" "}]}',
                                  b'{"materials":[{"kind":"url","content":"x"}]}'])
def test_invalid_material_is_rejected_at_upload(writer, admin, beer, data):
    with managed() as client:
        setup(client, admin)
        _, plan = plan_for(client, beer, data)
        confirm(client, beer, plan.json())
        response = send(client, beer, plan.json(), data)
        assert response.status_code == 422 and response.json()["code"] == "INVALID_MATERIAL"
        assert lookup(client, beer) == []
        _, plan = plan_for(client, beer, data, type="其他")
        assert plan.status_code == 400


def test_failed_summary_retries_only_summary_job(writer, admin, beer):
    writer["status"] = "failed"
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda r: r["status"] == "failed")
        assert state["reason"] == "summary_failed" and state["retryable"]
        assert client.post(run["status_url"] + "/retry", headers=beer, json={"attempt": 1}).status_code == 202
        until(client, beer, run, lambda r: r["status"] == "succeeded")
    assert writer["writes"] == ["/v1/jobs", "/v1/jobs/sum-1/retry"]


def test_refused_model_is_retried_and_stays_available(writer, admin, beer):
    writer["reject"] = True
    with managed() as client:
        run = start(client, admin, beer)
        state = until(client, beer, run, lambda r: r["status"] == "failed" and r["attempt"] == 3)
        assert state["reason"] == "destination_changed" and state["retryable"]
        assert NAME in {op["id"] for op in business(client, beer)}


@pytest.mark.parametrize("kind", ["type", "answer"])
def test_wrong_summary_result_not_delivered(writer, admin, beer, kind):
    writer["type"] = "图文" if kind == "type" else "其他"
    with managed() as client:
        run = start(client, admin, beer, **({"type": "视频"} if kind == "type" else {}))
        assert until(client, beer, run, lambda r: r["status"] == "failed")["reason"] == "result_invalid"


@pytest.mark.parametrize("fmt,code", [("mp4", None), ("mov", None), ("mkv", None), ("wav", None),
                                      ("aac", "UNSUPPORTED_FORMAT"), ("opus", "UNSUPPORTED_FORMAT")])
def test_recording_formats_match_node(voice, admin, beer, fmt, code):
    with managed() as client:
        approve_voice(client, admin)
        form = intent(client, beer)
        form["input"]["format"] = fmt
        formats = business(client, beer)[0]["input"]["formats"]
        assert (fmt in formats) == (code is None)
        response = client.post("/v1/plans", headers=beer, json=form)
        assert response.status_code == (400 if code else 200) and response.json().get("code") == code


def test_size_limit_comes_from_node_and_deployment(voice, admin, beer, monkeypatch):
    voice.capability["limits"]["max_upload_bytes"] = 20 * 1024**3
    monkeypatch.setenv("HOME_MAX_RECORDING_BYTES", str(2 * 1024**3))
    with managed() as client:
        approve_voice(client, admin)
        assert business(client, beer)[0]["input"]["max_bytes"] == 2 * 1024**3
        monkeypatch.setattr(client.app.state.inbox.files, "ensure_capacity", lambda *args: None)
        form = intent(client, beer)
        form["input"]["bytes"] = 1024**3
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert plan["expires_in_seconds"] == 300 and plan["upload_seconds"] == 300 + 1024
        form["input"]["bytes"] = 2 * 1024**3 + 1
        response = client.post("/v1/plans", headers=beer, json=form)
        assert response.status_code == 400 and response.json()["code"] == "TOO_LARGE"


def test_upload_may_outlive_confirmation_and_leaves_time_to_submit(voice, admin, beer, monkeypatch):
    import asyncio
    import time

    with managed() as client:
        approve_voice(client, admin)
        monkeypatch.setattr(inbox_module, "PLAN_SECONDS", 1)
        monkeypatch.setattr(inbox_module, "upload_seconds", lambda size: 30)
        form = intent(client, beer)
        plan = client.post("/v1/plans", headers=beer, json=form).json()
        assert confirm(client, beer, plan).status_code == 200

        async def chunks():
            yield b"orig"
            await asyncio.sleep(1.5)
            # 节点短暂失联时，home 仍可把录音收完。
            inbox = client.app.state.inbox
            inbox.catalog.background_result("beebox", "failed", int(time.time()))
            # 长上传期间，设备会话可以正常续期或到期。
            with inbox.store.transaction() as db:
                db.execute("UPDATE home_devices SET session_digest=? WHERE device_id=?", (b"rotated", device))
            yield b"inal"

        async def upload():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                         base_url="https://testserver") as c:
                return await c.post("/v1/files", content=chunks(), headers={
                    **beer, "Content-Type": "application/octet-stream", "X-Plan-Id": plan["plan_id"],
                    "X-Request-Id": "up-1"})

        with client.app.state.inbox.store.transaction(write=False) as db:
            [(device, session)] = db.execute("SELECT device_id,session_digest FROM home_devices").fetchall()
        response = asyncio.run(upload())
        assert response.status_code == 201, response.text
        with client.app.state.inbox.store.transaction() as db:
            db.execute("UPDATE home_devices SET session_digest=?", (session,))
        assert lookup(client, beer) == [response.json()]
