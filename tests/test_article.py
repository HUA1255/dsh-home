"""托管图文。独立临时库，只有一个合成的 Brew 业务端点。"""

import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from .conftest import bearer, business, revoke, stopped
from .fake_brew import WECHAT_URL, wechat_article
from .test_catalog import CATALOG, admin, beer, change, identities, managed
from .test_inbox import confirm, submit
from .test_managed_transcription import until

NAME = "article.save"
VISION = "X-Brew-Vision-Model"
SITES = ["wechat", "x", "xiaohongshu"]


class Content:
    def __init__(self):
        self.manifest = json.loads((Path(__file__).parents[1] / "contracts/v1/nodes.json").read_text())[1]
        caps = self.manifest["capabilities"]
        caps[0]["platforms"] = SITES
        caps.append(dict(id="link.resolve", major=1, binding="brew.resolve.v1", platforms=SITES,
                         accepts=["link.url"], produces=["link.metadata", "media.direct"],
                         execution="sync", data_use=["external_site"], ready=True))
        caps[2]["ready"] = True
        self.headers = {}
        self.ocr = dict(source_job_id="album", images=[
            dict(file_id="first", filename="01.png", text="字", description="图", error_code=None, error=None),
            dict(file_id="second", filename="02.png", text="", description="", error_code="INVALID_IMAGE",
                 error="internal detail")], material="## 图 1\n文字：字\n内容：图")
        self.calls = []
        self.errors = {}
        self.poll_timeout = None
        self.job = {"id": "album", "kind": "collect", "status": "succeeded", "retryable": False}
        self.album = "album"
        self.vision_error = None
        self.vision_headers = []
        self.after_images = None
        self.second = PNG
        self.resolved = wechat_article(images=[], text="整篇文字", canonical_url=WECHAT_URL + "?scene=1")
        self.collected = dict(self.resolved, files=[])

    async def respond(self, request):
        assert request.url.host == "127.0.0.1" and request.url.port == 31416
        if self.headers.get("X-Node-Access-Mode") == "local":
            assert "authorization" not in request.headers
        else:
            assert request.headers["authorization"] == "Bearer restricted"
        path = request.url.path
        if path == "/v1/permissions":
            return httpx.Response(403, json={"stage": "auth", "error_code": "AUTH_FORBIDDEN"})
        if path == CATALOG:
            return httpx.Response(200, json=self.manifest, headers=self.headers)
        self.calls.append((path, json.loads(request.content) if request.content else None))
        if path == self.poll_timeout:
            raise httpx.ReadTimeout("interrupted")
        if path in self.errors:
            error = self.errors.pop(path)
            if isinstance(error, Exception):
                raise error
            return error
        if path == "/v1/resolve":
            return httpx.Response(200, json=self.resolved)
        if "/vision" in path or (path == "/v1/jobs" and self.calls[-1][1]["kind"] == "read_images"):
            job = {"id": "vision", "kind": "read_images", "status": "succeeded", "retryable": False}
            if path in ("/v1/jobs", "/v1/jobs/vision/retry"):
                self.vision_headers.append(request.headers.get(VISION))
            if path == "/v1/jobs/vision/retry":
                self.vision_error = None
                return httpx.Response(200, json=job)
            if self.vision_error == 422:
                return httpx.Response(422, json={"error_code": "INVALID_REQUEST", "stage": "validation"})
            if self.vision_error in (404, 412):
                return httpx.Response(self.vision_error, json={"error_code": "JOB_NOT_FOUND"})
            if self.vision_error:
                job.update(status="failed", retryable=self.vision_error == "temporary", error_code=self.vision_error)
            if path == "/v1/jobs":
                assert request.headers[VISION] == self.headers[VISION]
                return httpx.Response(201, json=job)
            if path.endswith("/result"):
                return httpx.Response(200, json={"job_id": "vision", "status": "succeeded",
                                                 "kind": "read_images", "result": self.ocr})
            return httpx.Response(200, json=job)
        assert VISION not in request.headers
        job = self.job
        path = path.replace(self.album, "album")
        if path == "/v1/jobs/album/retry":
            job.update(status="succeeded", retryable=False)
            return httpx.Response(200, json=job)
        if path == "/v1/jobs":
            return httpx.Response(201, json=job)
        if path == "/v1/jobs/album":
            return httpx.Response(200, json=job)
        if path == "/v1/jobs/album/result":
            return httpx.Response(200, json={"job_id": self.album, "status": "succeeded", "kind": "collect",
                                             "result": self.collected})
        if path == "/v1/jobs/album/files":
            files = self.collected["files"]
            return httpx.Response(200, json={"items": files, "total": len(files)})
        if path.startswith("/v1/jobs/album/files/"):
            if self.after_images and path.endswith("/second/content"):
                self.after_images()
            image = self.second if path.endswith("/second/content") else PNG
            return httpx.Response(200, content=image, headers={"content-type": "image/png"})
        raise AssertionError(path)


@pytest.fixture
def node(identities, monkeypatch):
    fake = Content()
    monkeypatch.setenv("HOME_BREW_BASE_URL", "http://127.0.0.1:31416")
    monkeypatch.setenv("HOME_BREW_INSTANCE_ID", "content-b")
    monkeypatch.setenv("HOME_BREW_BUSINESS_TOKEN", "restricted")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(fake.respond))
    return fake


def approve(client, admin, beer, *, vision=False):
    change(client, admin, "add", 0, node="brew")
    change(client, admin, "test", 1, node="brew")
    caps = ["link.resolve", "content.collect"] + (["image.read"] if vision else [])
    change(client, admin, "approve", 2, node="brew", capabilities=caps)
    op = next(op for op in business(client, beer) if op["id"] == NAME)
    assert op["id"] == NAME and op["required_outputs"] == ["article.md"]
    return dict(operation=NAME, major=1, offer_revision=op["offer_revision"],
                delivery_target="work", input={"kind": "link.url", "url": WECHAT_URL}, options={})


def start(client, beer, intent):
    plan = client.post("/v1/plans", headers=beer, json=intent).json()
    assert plan["outputs"] == ["article.md"]
    assert confirm(client, beer, plan).status_code == 200
    body = dict(intent, plan_id=plan["plan_id"], request_id="article1")
    run = submit(client, beer, body).json()
    assert submit(client, beer, body).json()["run_id"] == run["run_id"]
    return run


def finish(client, beer, run, status="succeeded"):
    result = until(client, beer, run, lambda r: r["status"] not in ("queued", "running"))
    assert result["status"] == status, result
    if status != "succeeded":
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        return result
    manifest = client.get(run["status_url"] + "/result", headers=beer).json()
    return manifest, {a["role"]: client.get("/v1/artifacts/" + a["id"] + "/content", headers=beer).content
                      for a in manifest["artifacts"]}


def test_wechat_without_models_or_voice_collects_submitted_url_once(node, admin, beer):
    with managed() as client:
        intent = approve(client, admin, beer)
        manifest, files = finish(client, beer, start(client, beer, intent))
        assert manifest["source"] == dict(intent["input"], platform="wechat", work_id=None, image_count=0,
            canonical_url=node.resolved["canonical_url"], title="一篇公众号文章", author="某某公众号",
            published_at="2026-12-01T08:00:00+08:00")
        assert manifest["missing"] == []
        assert files == {"article.md": "整篇文字".encode()}
        assert [c for c in node.calls if c[1]] == [
            ("/v1/resolve", {"url": WECHAT_URL}), ("/v1/jobs", {"kind": "collect", "url": WECHAT_URL})]


def test_only_supported_article_sites_are_admitted(node, admin, beer):
    node.manifest["capabilities"][0]["platforms"] = ["wechat"]
    with managed() as client:
        intent = approve(client, admin, beer)
        for url in ("https://mp.weixin.qq.com:80/s/id", "https://user@mp.weixin.qq.com/s/id",
                    WECHAT_URL + "?target=https://mp.weixin.qq.com/s/another", "https://mp.weixin.qq.com/s",
                    "https://mp.weixin.qq.com.evil.test/s/id", WECHAT_URL + "\n", "https://x.com/a/status/1",
                    "https://www.mp.weixin.qq.com/s/id", "https://www.youtube.com/watch?v=1"):
            form = dict(intent, input=dict(kind="link.url", url=url))
            assert client.post("/v1/plans", headers=beer, json=form).status_code == 400, url
        for options in ({"read_images": True}, {"read_images": 1}, {"foo": 0}):
            assert client.post("/v1/plans", headers=beer, json=dict(intent, options=options)).status_code == 400
        assert not node.calls


def test_lost_replies_are_sent_again_without_asking(node, admin, beer):
    node.errors.update({"/v1/resolve": httpx.ReadTimeout("lost"), "/v1/jobs": httpx.ReadTimeout("lost")})
    with managed() as client:
        finish(client, beer, start(client, beer, approve(client, admin, beer)))
        assert [path for path, body in node.calls if body] == ["/v1/resolve", "/v1/resolve", "/v1/jobs", "/v1/jobs"]


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aALsAAAAASUVORK5CYII=")


def illustrated(node):
    node.resolved = wechat_article()
    node.collected = dict(node.resolved, files=[
        dict(id=i, filename=f"{n:02d}.png", content_type="image/png", size_bytes=len(PNG),
             sha256=hashlib.sha256(PNG).hexdigest(), download_url=f"/v1/jobs/album/files/{i}/content")
        for n, i in enumerate(("first", "second"), 1)])


def test_originals_are_referenced_in_order_and_fully_verified(node, admin, beer):
    illustrated(node)
    with managed() as client:
        intent = approve(client, admin, beer)
        result, files = finish(client, beer, start(client, beer, intent))
        assert result["source"]["image_count"] == 2
        assert {a["role"]: a["media_type"] for a in result["artifacts"]} == {
            "article.md": "text/markdown", "image-0001.png": "image/png", "image-0002.png": "image/png"}
        assert files["image-0001.png"] == files["image-0002.png"] == PNG
        assert files["article.md"].decode() == (
            "## 第一节\n\n开头一段。\n\n![](image-0001.png)\n\n中间一段。\n\n![](image-0002.png)\n\n结尾。")


@pytest.mark.parametrize("site", ["x", "xiaohongshu"])
def test_post_and_short_note_identity_and_content(site, node, admin, beer):
    from .fake_brew import NOTE_URL, X_URL, collect_result, resolve_reply, x_post

    illustrated(node)
    [first, second] = node.collected["files"]
    if site == "x":
        node.resolved = x_post()
        node.collected = dict(node.resolved, files=[first])
        original, url, expected = X_URL, X_URL, "20"
    else:
        node.resolved = resolve_reply("image")
        node.collected = collect_result(files=()) | {"files": [first, second]}
        original, url, expected = "https://xhslink.com/a/example", NOTE_URL, "68a1b2c3d4e5f60718293a4b"
    with managed() as client:
        intent = approve(client, admin, beer)
        intent["input"]["url"] = original
        manifest, files = finish(client, beer, start(client, beer, intent))
        assert manifest["source"]["work_id"] == expected
        assert manifest["source"]["url"] == original
        assert ("/v1/jobs", {"kind": "collect", "url": url}) in node.calls
        assert "![](image-0001.png)" in files["article.md"].decode()
        assert (node.collected.get("text") or "周末去江边散步") in files["article.md"].decode()


@pytest.mark.parametrize("change", ["wrong_page", "off_site", "wrong_note"])
def test_other_work_never_reaches_delivery(change, node, admin, beer):
    from .fake_brew import NOTE_URL, collect_result, resolve_reply

    illustrated(node)
    if change == "wrong_page":
        node.resolved["canonical_url"] = WECHAT_URL + "x"
    if change == "off_site":
        node.resolved["canonical_url"] = "https://other.test/path"
    if change == "wrong_note":
        node.resolved = resolve_reply("image")
        node.collected = collect_result(files=(), note_id="different") | {"files": node.collected["files"]}
    with managed() as client:
        intent = approve(client, admin, beer)
        if change == "wrong_note":
            intent["input"]["url"] = NOTE_URL
        failed = finish(client, beer, start(client, beer, intent), "failed")
        assert failed["reason"] == "result_invalid" and failed["retryable"]


def picture(format):
    from io import BytesIO

    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (32, 24), "red").save(output, format)
    return output.getvalue()


@pytest.mark.parametrize("format,mime", [("HEIF", "image/heic"), ("AVIF", "image/avif")])
def test_phone_photos_are_saved_as_jpeg(format, mime, node, admin, beer):
    from io import BytesIO

    from PIL import Image

    from .fake_brew import NOTE_URL, collect_result, resolve_reply

    illustrated(node)
    first, second = node.collected["files"]
    node.second = picture(format)
    second.update(filename="02." + mime[-4:], content_type=mime, size_bytes=len(node.second),
                  sha256=hashlib.sha256(node.second).hexdigest())
    node.resolved = resolve_reply("image")
    node.collected = collect_result(files=()) | {"files": [first, second]}
    with managed() as client:
        intent = approve(client, admin, beer)
        intent["input"]["url"] = NOTE_URL
        result, files = finish(client, beer, start(client, beer, intent))
        assert {a["role"]: a["media_type"] for a in result["artifacts"]}["image-0002.jpg"] == "image/jpeg"
        with Image.open(BytesIO(files["image-0002.jpg"])) as image:
            assert image.format == "JPEG" and image.size == (32, 24)
        assert result["source"]["image_count"] == 2 and "![](image-0002.jpg)" in files["article.md"].decode()


@pytest.mark.parametrize("problem", ["absent", "checksum", "unreadable", "oversized"])
def test_one_bad_image_does_not_hold_back_the_article(problem, node, admin, beer):
    illustrated(node)
    first, second = node.collected["files"]
    if problem == "absent":
        node.collected["files"].pop(0)
    if problem == "checksum":
        first["sha256"] = "0" * 64
    if problem == "unreadable":
        node.second = b"not an image"
        first.update(id="second", size_bytes=12, sha256=hashlib.sha256(node.second).hexdigest(),
                     content_type="image/heic", filename="01.heic")
        second["id"] = "first"
    if problem == "oversized":
        first["size_bytes"] = 33 * 1024**2
    with managed() as client:
        result, files = finish(client, beer, start(client, beer, approve(client, admin, beer)))
        assert result["source"]["image_count"] == 1 and files["image-0001.png"] == PNG
        assert files["article.md"].decode() == (
            "## 第一节\n\n开头一段。\n\n（这张图没能保存，可打开原文查看）\n\n中间一段。\n\n![](image-0001.png)\n\n结尾。")


def test_only_selected_verified_vision_is_disclosed_and_partial_output_survives(node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    with managed() as client:
        intent = approve(client, admin, beer, vision=True)
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        assert len(plan["disclosures"]) == 1
        intent["options"] = {"read_images": True}
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        assert plan["disclosures"][1] == {"material": "images", "destination": "OpenCode Go / approved/model"}
        result, files = finish(client, beer, start(client, beer, intent))
        assert result["missing"] == ["ocr-0002.txt"]
        assert files["ocr.txt"].decode() == "## 图 1\n文字：字\n内容：图"
        assert node.calls[-3] == ("/v1/jobs", {"kind": "read_images", "source_job_id": "album",
                                              "file_ids": ["first", "second"]})
        assert files["image-0002.png"] == PNG
        assert "internal detail" not in str(result)


def test_no_model_header_never_dispatches_vision(node, admin, beer):
    with managed() as client:
        intent = approve(client, admin, beer, vision=True)
        [offer] = business(client, beer)
        assert not offer["options"]
        intent["options"] = {"read_images": True}
        assert client.post("/v1/plans", headers=beer, json=intent).status_code == 400
        assert not node.calls


def retry(client, beer, failed):
    return client.post(failed["status_url"] + "/retry", json={"attempt": failed["attempt"]}, headers=beer)


def test_known_failure_retries_only_original_job_after_restart(node, admin, beer):
    node.job.update(status="failed", retryable=True)
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        failed = finish(client, beer, run, "failed")
        assert failed["step"] == "collect" and failed["retryable"]
    with managed() as client:
        assert retry(client, beer, failed).status_code == 202
        assert retry(client, beer, failed).status_code == 409
        finish(client, beer, run)
        paths = [path for path, _ in node.calls]
        assert paths.count("/v1/resolve") == paths.count("/v1/jobs") == paths.count("/v1/jobs/album/retry") == 1


def test_submission_stops_after_two_resends_and_can_be_retried(node, admin, beer):
    node.poll_timeout = "/v1/jobs"
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        failed = until(client, beer, run, lambda r: r["status"] == "failed" and r["attempt"] == 4)
        assert failed["reason"] == "submission_unknown" and failed["retryable"]
        assert [path for path, _ in node.calls].count("/v1/jobs") == 3
    node.poll_timeout = None
    with managed() as client:
        assert retry(client, beer, failed).status_code == 202
        finish(client, beer, run)


@pytest.mark.parametrize("status", [404, 503])
def test_recopy_only_missing_file_or_rebuild_entire_expired_version(status, node, admin, beer):
    illustrated(node)
    node.errors["/v1/jobs/album/files/second/content"] = httpx.Response(status, json={"error_code": "FILE_NOT_FOUND"})
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        if status == 404:
            failed = finish(client, beer, run, "failed")
            assert failed["step"] == "images" and failed["reason"] == "collection_expired" and failed["retryable"]
            node.job["id"] = node.album = "replacement"
            for item in node.collected["files"]:
                item["download_url"] = item["download_url"].replace("album", "replacement")
            assert retry(client, beer, failed).status_code == 202
        result, files = finish(client, beer, run)
        paths = [path for path, _ in node.calls]
        assert paths.count("/v1/resolve") == paths.count("/v1/jobs/album/files/first/content") == 1
        assert paths.count("/v1/jobs") == (2 if status == 404 else 1)
        assert paths.count("/v1/jobs/replacement/files/first/content") == int(status == 404)
        assert files["image-0001.png"] == files["image-0002.png"] == PNG


def read_images(client, admin, beer):
    intent = approve(client, admin, beer, vision=True)
    intent["options"] = {"read_images": True}
    return start(client, beer, intent)


@pytest.mark.parametrize("error", [404, "INVALID_IMAGE", "temporary"])
def test_vision_failure_never_refetches_verified_originals(error, node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.vision_error = error
    with managed() as client:
        run = read_images(client, admin, beer)
        if error == "temporary":
            failed = finish(client, beer, run, "failed")
            assert failed["retryable"] and failed["step"] == "read_images"
            assert retry(client, beer, failed).status_code == 202
        result, files = finish(client, beer, run)
        assert node.vision_headers == ["approved/model"] * (2 if error == "temporary" else 1)
        assert files["image-0002.png"] == PNG
        assert [path for path, _ in node.calls].count("/v1/jobs") == 2
        if error != "temporary":
            assert set(result["missing"]) == {"ocr.txt", "ocr-0001.txt", "ocr-0002.txt"}
            assert "ocr.txt" not in files


@pytest.mark.parametrize("error", [412, "DESTINATION_MISMATCH"])
def test_refused_model_leaves_images_unread_but_saves_the_article(error, node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.vision_error = error
    with managed() as client:
        result, files = finish(client, beer, read_images(client, admin, beer))
        assert "ocr.txt" in result["missing"] and files["image-0002.png"] == PNG
        assert node.vision_headers == ["approved/model"] * 3
        assert business(client, beer)[0]["options"]


def test_cannot_forward_origin_job_id_to_different_instance(node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.after_images = lambda: node.manifest.update(instance_id="other")
    with managed() as client:
        finish(client, beer, read_images(client, admin, beer), "waiting")
        assert not node.vision_headers


def test_selected_read_without_photos_is_skipped(node, admin, beer):
    node.headers[VISION] = "approved/model"
    with managed() as client:
        result, files = finish(client, beer, read_images(client, admin, beer))
        assert list(files) == ["article.md"] and not result["missing"] and not node.vision_headers


def test_device_revoked_after_collect_blocks_new_vision_dispatch(node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.job.update(status="running")
    with managed() as client:
        run = read_images(client, admin, beer)
        until(client, beer, run, lambda r: r["step"] == "collect" and r["status"] == "running")
        revoke(client, admin, beer)
    node.job.update(status="succeeded")
    with managed() as client:
        waiting = stopped(client, admin, run)
        assert waiting["step"] == "read_images" and waiting["reason"] == "node_unverified"
        assert not node.vision_headers
        assert [path for path, _ in node.calls].count("/v1/jobs") == 1


def test_cancel_while_running_is_local_and_survives_restart(node, admin, beer):
    node.job.update(status="running")
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        until(client, beer, run, lambda r: r["status"] == "running" and r["step"] == "collect")
        response = client.post(run["status_url"] + "/cancel", headers=beer)
        assert response.status_code == 202 and response.json()["reason"] == "remote_cancel_unavailable"
    node.job.update(status="succeeded")
    with managed() as client:
        waiting = finish(client, beer, run, "cancelled")
        assert waiting["cancel_requested_at"] and not waiting["retryable"]
        assert not any("cancel" in path for path, _ in node.calls)


def test_known_temporary_resolve_failure_allows_explicit_retry(node, admin, beer):
    node.errors["/v1/resolve"] = httpx.Response(503, json={"error_code": "WECHAT_VERIFICATION", "stage": "resolve"})
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        failed = finish(client, beer, run, "failed")
        assert failed["step"] == "resolve" and failed["retryable"] and failed["reason"] == "resolve_failed"
        assert retry(client, beer, failed).status_code == 202
        finish(client, beer, run)
        assert [path for path, _ in node.calls].count("/v1/resolve") == 2


@pytest.mark.parametrize("field", ["source_job_id", "file_id"])
def test_wrong_ocr_source_is_left_out(field, node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    if field == "source_job_id":
        node.ocr[field] = "another"
    else:
        node.ocr["images"][0][field] = "second"
    with managed() as client:
        result, files = finish(client, beer, read_images(client, admin, beer))
        assert "ocr.txt" in result["missing"] and "ocr.txt" not in files


def test_local_mode_end_to_end_does_not_forward_legacy_credentials(node, admin, beer, monkeypatch):
    monkeypatch.delenv("HOME_BREW_BUSINESS_TOKEN")
    monkeypatch.setenv("HOME_BREW_ACCESS_MODE", "local")
    monkeypatch.setenv("HOME_BREW_TOKEN", "legacy-only")
    node.headers["X-Node-Access-Mode"] = "local"
    illustrated(node)
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        result, files = finish(client, beer, run)
        assert files["image-0002.png"] == PNG
        delivery = result["delivery_id"]
        request = {"delivery_id": delivery, "target": "work", "manifest_version": 1}
        url = f"/v1/deliveries/{delivery}/ack"
        response = client.post(url, headers=beer, json=request)
        assert response.status_code == 200
        assert client.post(url, headers=beer, json=request).json()["receipt_id"] == response.json()["receipt_id"]


def test_model_switched_after_acceptance_is_used_directly(node, admin, beer):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.after_images = lambda: node.headers.update({VISION: "other/model"})
    with managed() as client:
        _, files = finish(client, beer, read_images(client, admin, beer))
        assert "ocr.txt" in files and node.vision_headers == ["other/model"]


@pytest.mark.parametrize(("step", "job"), [("collect", "album"), ("read_images", "vision")])
def test_cancel_after_poll_timeouts_stays_unconfirmed_across_restart(step, job, node, admin, beer, monkeypatch):
    from itertools import count
    from types import SimpleNamespace

    from home_service import article

    illustrated(node)
    node.headers[VISION] = "approved/model"
    monkeypatch.setattr(article, "time", SimpleNamespace(time=count(100, 10).__next__))
    node.poll_timeout = "/v1/jobs/" + job
    with managed() as client:
        run = read_images(client, admin, beer)
        failed = finish(client, beer, run, "waiting")
        assert failed["step"] == step and failed["reason"] == "node_unverified"
        assert node.calls.count((node.poll_timeout, None)) == 5
        cancel = client.post(run["status_url"] + "/cancel", headers=beer).json()
        assert cancel["status"] == "cancelled" and cancel["reason"] == "remote_cancel_unavailable"
    calls = node.calls.copy()
    with managed() as client:
        waiting = finish(client, beer, run, "cancelled")
        assert waiting["cancel_requested_at"] == cancel["cancel_requested_at"]
        assert not waiting["retryable"] and retry(client, beer, failed).status_code == 409
        assert node.calls == calls


@pytest.mark.parametrize("empty", [True, False])
def test_rejected_vision_only_falls_back_after_checking_expired_source(node, admin, beer, empty):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.vision_error = 422
    listing = "/v1/jobs/album/files"
    if empty:
        node.errors[listing] = httpx.Response(200, json={"items": [], "total": 0})
    with managed() as client:
        run = read_images(client, admin, beer)
        until(client, beer, run, lambda r: r["step"] == "read_images")
    with managed() as client:
        result, files = finish(client, beer, run)
        assert set(result["missing"]) == {"ocr.txt", "ocr-0001.txt", "ocr-0002.txt"}
        assert "ocr.txt" not in files and files["image-0001.png"] == files["image-0002.png"] == PNG
        assert node.calls[-1] == (listing, None)
        assert [data["kind"] for path, data in node.calls if path == "/v1/jobs"] == ["collect", "read_images"]
        assert node.calls.count((listing + "/second/content", None)) == 1


@pytest.mark.parametrize("code", ["WECHAT_BLOCKED", "X_SUSPENDED", "X_PROTECTED", "AUTH_FORBIDDEN", "OTHER"])
def test_site_restrictions_do_not_invalidate_business_access(node, admin, beer, code):
    from .fake_brew import X_URL

    stage = "auth" if code == "AUTH_FORBIDDEN" else "resolve"
    node.errors["/v1/resolve"] = httpx.Response(403, json={"stage": stage, "error_code": code})
    with managed() as client:
        intent = approve(client, admin, beer)
        if code.startswith("X_"):
            intent["input"]["url"] = X_URL
        run = start(client, beer, intent)
        if code in ("AUTH_FORBIDDEN", "OTHER"):
            assert finish(client, beer, run, "waiting")["reason"] == "node_unverified"
            assert not business(client, beer)
        else:
            failure = finish(client, beer, run, "failed")
            assert failure["reason"] == "site_restricted" and not failure["retryable"]
            assert business(client, beer)
        assert len(node.calls) == 1


@pytest.mark.parametrize("selected", [False, True])
def test_vision_readiness_drop_preserves_only_plain_article_access(node, admin, beer, selected):
    illustrated(node)
    node.headers[VISION] = "approved/model"
    with managed() as client:
        intent = approve(client, admin, beer, vision=True)
        if selected:
            intent["options"] = {"read_images": True}
        node.manifest["capabilities"][2]["ready"] = False
        run = start(client, beer, intent)
        result, files = finish(client, beer, run)
        assert files["image-0002.png"] == PNG and "ocr.txt" not in files
        assert ("ocr.txt" in result["missing"]) == selected
        [op] = business(client, beer)
        assert not op["options"] and not op["optional_outputs"] and len(op["data_use"]) == 1
        assert op["offer_revision"] != intent["offer_revision"]
        reduced = dict(intent, offer_revision=op["offer_revision"], options={})
        assert client.post("/v1/plans", headers=beer, json=reduced).status_code == 200
        reduced["options"] = {"read_images": True}
        assert client.post("/v1/plans", headers=beer, json=reduced).status_code == 400
        assert not node.vision_headers


@pytest.mark.parametrize("phase", ["download", "insert", "publish"])
def test_disk_pressure_blocks_only_missing_writes_and_resumes_after_restart(phase, node, admin, beer, monkeypatch):
    import shutil
    from types import SimpleNamespace

    from home_service import article

    illustrated(node)
    now = 100
    monkeypatch.setattr(article, "time", SimpleNamespace(time=lambda: now))
    disk = SimpleNamespace(free=2**30)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: disk)
    reserve = 64 * 1024**2
    if phase == "download":
        disk.free = reserve + len(PNG) - 1
    else:
        # 下载中有其他写入，或只够保存单张原图、装不下整份成果。
        available = len(PNG) - 1 if phase == "insert" else 2 * len(PNG)
        node.after_images = lambda: setattr(disk, "free", reserve + available)
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        paused = until(client, beer, run, lambda r: r.get("reason") or r["status"] == "succeeded")
        assert paused.get("reason") == "insufficient_storage" and paused["step"] == "images"
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        assert len([p for p, _ in node.calls if p.endswith("/content")]) == (0 if phase == "download" else 2)
    calls = node.calls.copy()
    node.after_images = None
    disk.free = 2**30
    with managed() as client:
        paused = client.get(run["status_url"], headers=beer).json()
        assert paused["reason"] == "insufficient_storage" and node.calls == calls
        now += 60
        _, files = finish(client, beer, run)
        assert files["image-0001.png"] == files["image-0002.png"] == PNG
        assert node.calls.count(("/v1/jobs/album/files/first/content", None)) == 1
        assert node.calls.count(("/v1/jobs/album/files/second/content", None)) == (2 if phase == "insert" else 1)


def test_sqlite_full_on_second_image_rolls_back_and_backs_off(node, admin, beer, monkeypatch):
    import sqlite3
    import time
    from types import SimpleNamespace

    from home_service import article

    now = 100
    monkeypatch.setattr(article, "time", SimpleNamespace(time=lambda: now))
    illustrated(node)
    node.second = PNG + bytes(2**20)
    node.collected["files"][1].update(size_bytes=len(node.second), sha256=hashlib.sha256(node.second).hexdigest())
    connect = sqlite3.connect

    def limited(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("PRAGMA max_page_count=1")
        return db

    def fill():
        monkeypatch.setattr(sqlite3, "connect", limited)

    node.after_images = fill
    second = ("/v1/jobs/album/files/second/content", None)
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        paused = until(client, beer, run, lambda r: r.get("reason") or node.calls.count(second) > 1)
        assert paused.get("reason") == "insufficient_storage"
        time.sleep(.25)
        assert node.calls.count(second) == 1
        assert not client.get("/v1/deliveries", headers=beer).json()["deliveries"]
        node.after_images = None
        monkeypatch.setattr(sqlite3, "connect", connect)
        now += 60
        _, files = finish(client, beer, run)
        assert files["image-0002.png"] == node.second
        assert node.calls.count(("/v1/jobs/album/files/first/content", None)) == 1
        assert node.calls.count(second) == 2


def test_storage_pause_after_explicit_vision_rejection_never_resubmits(node, admin, beer, monkeypatch):
    import shutil
    from types import SimpleNamespace

    from home_service import article

    illustrated(node)
    node.headers[VISION] = "approved/model"
    node.vision_error = 404
    now = 100
    disk = SimpleNamespace(free=2**30)
    monkeypatch.setattr(article, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: disk)
    node.after_images = lambda: setattr(disk, "free", 64 * 1024**2 + len(PNG))
    with managed() as client:
        run = read_images(client, admin, beer)
        paused = until(client, beer, run, lambda r: r.get("reason"))
        assert paused["reason"] == "insufficient_storage"
    disk.free = 2**30
    now += 60
    with managed() as client:
        manifest, files = finish(client, beer, run)
        assert "ocr.txt" in manifest["missing"] and files["image-0002.png"] == PNG
        assert len(node.vision_headers) == 1


def test_running_collection_reports_title_and_progress(node, admin, beer):
    node.resolved["title"] = node.collected["title"] = "文章标题"
    node.job.update(status="running", stage="resolve", progress=.2)
    with managed() as client:
        run = start(client, beer, approve(client, admin, beer))
        status = until(client, beer, run, lambda r: r.get("progress"))
        assert (status["step"], status["stage"], status["progress"], status["title"]) == (
            "collect", "resolve", .2, "文章标题")
