"""从实际旧表结构升级，核对原记录、服务边界和历史授权。"""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from home_service.admin import main
from home_service.identity import IdentityStore

from .conftest import AUTH, bearer
from .test_catalog import managed

AUDIO = "/v1/history/old/audio"
OLD = {
    "id": "old", "title": "开会 #1.wav", "kind": "recording",
    "created_at": "2026-10-01T10:00:00+00:00", "has_audio": True,
}


@pytest.fixture
def legacy(tmp_path, monkeypatch, request):
    path = tmp_path / "home.sqlite3"
    monkeypatch.setenv("HOME_DB_PATH", str(path))
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("""CREATE TABLE recordings (
            id TEXT PRIMARY KEY, filename TEXT, original_path TEXT, steps TEXT, created_at TEXT,
            source_url TEXT, source_info TEXT, resolved TEXT, collected TEXT, image_text TEXT,
            transcript_md TEXT, transcript_srt TEXT, summary TEXT, error TEXT)""")
        db.execute("""INSERT INTO recordings VALUES ('old', ?, '/private/secret', '{"queue":"running"}',
            ?, NULL, NULL, NULL, NULL, NULL, '旧文字稿', '旧字幕', '旧摘要', 'private error')""",
                   (OLD["title"], OLD["created_at"]))
        db.execute("CREATE TABLE link_submissions(request_id TEXT PRIMARY KEY, recording_id TEXT)")
        db.execute("INSERT INTO link_submissions VALUES ('old-request','old')")
        db.execute("CREATE TABLE home_node_cleanup(job_id TEXT, status TEXT)")
        db.execute("INSERT INTO home_node_cleanup VALUES ('old-job','unconfirmed')")
        if getattr(request, "param", None) == "links":
            db.execute("""INSERT INTO recordings(id,filename,created_at,source_url,source_info)
                VALUES ('clip','private_url','2026-12-05','private_url','{"title":"视频标题"}')""")
            db.execute("""INSERT INTO recordings(id,filename,created_at,source_url,resolved,collected,image_text)
                VALUES ('note','private_url','2026-12-06','private_url',?,?, '读图正文')""",
                       (json.dumps({"kind": "mixed", "video_url": "private_signed_url"}),
                        json.dumps({"title": "图文标题", "desc": "图文内容", "files": ["private_path"]})))
        elif getattr(request, "param", None) == "article":
            db.execute("""INSERT INTO recordings(id,filename,created_at,source_url,collected)
                VALUES ('article','private_url','2026-12-05','private_url',?)""",
                       (json.dumps({"text": "公众号正文", "quote": {"text": "引用内容"}}),))
        elif getattr(request, "param", None) == "managed":
            db.execute("UPDATE recordings SET id='managed-v1', filename='another.wav'")
        elif hasattr(request, "param"):
            db.execute("UPDATE recordings SET filename=?", (request.param,))
        tables = ["recordings", "link_submissions", "home_node_cleanup"]
        before = [db.execute("SELECT * FROM " + table).fetchall() for table in tables]
        yield db
        assert [db.execute("SELECT * FROM " + table).fetchall() for table in tables] == before


def test_explicit_admin_init_preserves_unfinished_legacy_data(legacy, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    main(["init", str(tmp_path / "home.sqlite3")])
    admin = capsys.readouterr().out.strip()
    for _ in range(2):
        with managed() as client:
            assert client.get("/admin/v1/identity", headers=bearer(admin)).status_code == 200
            assert client.get("/recordings/old", headers=AUTH).status_code == 404


@pytest.fixture
def authorized(legacy, tmp_path, monkeypatch):
    identities = IdentityStore(tmp_path / "home.sqlite3", migrate=True)
    admin = identities.local_admin()
    from .test_pairing import approved, exchange

    with managed() as client:
        session = exchange(client, approved(client, bearer(admin))).json()
    device = session["session"]
    device_id = session["device_id"]
    monkeypatch.setenv("HOME_HISTORY_DEVICE_ID", device_id)
    return bearer(device)


def test_history_requires_current_device_and_explicit_local_scope(authorized, monkeypatch, tmp_path):
    store = IdentityStore(tmp_path / "home.sqlite3")
    admin = store.local_admin(rotate=True)
    other = bearer(store.approve_device(admin, app="beer", targets=["work"]))
    with managed() as client:
        device_id = client.get("/v1/identity", headers=authorized).json()["device_id"]
        for path in ["/v1/history", "/v1/history/old", AUDIO]:
            for headers, status in [({}, 401), (AUTH, 401), (bearer(admin), 403), (other, 403)]:
                response = client.get(path + "?device_id=" + device_id, headers=headers)
                assert response.status_code == status and "旧" not in response.text
            assert client.get("http://testserver" + path, headers=authorized).status_code == 403
            assert client.delete(path, headers=authorized).status_code == 405
            assert client.post(path, headers=authorized).status_code == 405
        page = client.get("/v1/history", headers=authorized)
        assert page.headers["cache-control"] == "no-store"
        sample = Path(__file__).parents[1] / "contracts/v1/history.json"
        contract = json.loads(sample.read_text(encoding="utf-8"))
        assert page.json() == contract["list"] == {"items": [OLD], "next_offset": None}
        assert client.get("/v1/history/old", headers=authorized).json() == contract["detail"] == {
            **OLD, "markdown": "旧文字稿", "srt": "旧字幕", "summary": "旧摘要",
            "image_text": None, "note_text": None}
        assert client.get("/v1/history/missing", headers=authorized).status_code == 404
    monkeypatch.delenv("HOME_HISTORY_DEVICE_ID")
    with managed() as client:
        assert client.get("/v1/history", headers=authorized).status_code == 403
    monkeypatch.setenv("HOME_HISTORY_DEVICE_ID", device_id)
    with managed() as client:
        assert client.post(f"/admin/v1/devices/{device_id}/revoke", headers=bearer(admin)).status_code == 200
        for path in ["/v1/history", "/v1/history/old", AUDIO]:
            assert client.get(path, headers=authorized).status_code == 401


@pytest.mark.parametrize("legacy", ["links"], indirect=True)
def test_pagination_exposes_link_titles_and_text_without_private_metadata(legacy, authorized):
    with managed() as client:
        first = client.get("/v1/history?limit=2", headers=authorized)
        assert "private" not in first.text
        assert first.json() == {"next_offset": 2, "items": [
            dict(id="note", kind="note", title="图文标题", created_at="2026-12-06", has_audio=False),
            dict(id="clip", kind="video", title="视频标题", created_at="2026-12-05", has_audio=False)]}
        page = client.get("/v1/history?offset=2&limit=2", headers=authorized)
        assert page.json() == {"next_offset": None, "items": [OLD]}
        item = client.get("/v1/history/note", headers=authorized)
        assert item.json()["note_text"] == "图文内容" and item.json()["image_text"] == "读图正文"
        assert "private" not in item.text
        for path in ["/v1/history/note/audio", "/v1/history/clip/audio"]:
            assert client.get(path, headers=authorized).status_code == 404
        for params in ["limit=0", "limit=101", "offset=-1"]:
            assert client.get("/v1/history?" + params, headers=authorized).status_code == 400


def test_local_audio_is_read_only_and_confined_to_explicit_directory(authorized, tmp_path, monkeypatch):
    originals = tmp_path / "archive"
    folder = originals / OLD["id"]
    folder.mkdir(parents=True)
    original = folder / OLD["title"]
    original.write_bytes(b"audio")
    with managed() as client:
        assert client.get(AUDIO, headers=authorized).status_code == 404
    monkeypatch.setenv("HOME_ORIGINALS_DIR", str(originals))
    for _ in range(2):
        with managed() as client:
            result = client.get(AUDIO, headers=authorized)
            assert result.content == original.read_bytes() == b"audio"
            assert result.headers["content-length"] == "5"
            assert result.headers["content-type"] == "application/octet-stream"
            assert "private" not in str(result.headers)
            part = client.get(AUDIO, headers=authorized | {"range": "bytes=1-2"})
            assert (part.status_code, part.content, part.headers["content-range"]) == (206, b"ud", "bytes 1-2/5")
    secret = tmp_path / "secret"
    secret.write_bytes(b"secret")
    original.unlink()
    original.symlink_to(secret)
    with managed() as client:
        assert client.get(AUDIO, headers=authorized).status_code == 404
        folder.rename(tmp_path / "hidden")
        folder.symlink_to(tmp_path / "hidden")
        assert client.get(AUDIO, headers=authorized).status_code == 404


@pytest.mark.parametrize("legacy", ["../secret", "/private/secret", ".", "..", "a\\secret", "%2e%2e%2fsecret"],
                         indirect=True)
def test_invalid_filenames_never_leave_home(authorized, legacy, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME_ORIGINALS_DIR", str(tmp_path))
    with managed() as client:
        assert "secret" not in client.get("/v1/history", headers=authorized).text
        assert client.get(AUDIO, headers=authorized).status_code == 404


@pytest.mark.parametrize("status,length,expected", [(200, 5, 200), (200, 500 * 1024 * 1024 + 1, 503),
                                                     (200, 6, 503), (307, 0, 503), (404, 0, 404)])
def test_webdav_reads_only_fixed_file_and_checks_length(authorized, monkeypatch, status, length, expected):
    import httpx

    monkeypatch.setenv("HOME_WEBDAV_URL", "https://storage.example.org/private/")
    monkeypatch.setenv("HOME_WEBDAV_USER", "test-user")
    monkeypatch.setenv("HOME_WEBDAV_PASSWORD", "test-secret")
    calls = []

    def respond(request):
        calls.append(request.method)
        assert request.url.host == "storage.example.org"
        assert request.url.path == "/private/录音原件/old/开会 #1.wav"
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(status, stream=httpx.ByteStream(b"audio"), headers={
            "content-length": str(length), "location": "https://elsewhere.invalid/"})

    def direct_only(**kwargs):
        assert not kwargs["trust_env"]
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "HTTPTransport", direct_only)
    with managed() as client:
        assert client.get(AUDIO, headers=AUTH).status_code == 401
        response = client.get(AUDIO, headers=authorized)
        assert response.status_code == expected
        if expected == 200:
            assert response.content == b"audio" and response.headers["content-length"] == "5"
        else:
            assert "private" not in response.text and "test-secret" not in response.text
    assert calls == ["GET"]


@pytest.mark.parametrize("legacy", ["article"], indirect=True)
def test_historical_article_text_and_quote_do_not_require_resolution(legacy, authorized):
    with managed() as client:
        item = client.get("/v1/history/article", headers=authorized).json()
        assert item["kind"] == "note"
        assert item["note_text"] == "公众号正文\n\n> 引用内容"
        assert not item["has_audio"]


def test_retired_request_numbers_cannot_be_looked_up_as_managed_runs(authorized):
    with managed() as client:
        for path in ["/links/requests/old-request", "/v1/links/requests/old-request"]:
            assert client.get(path, headers=authorized).status_code == 404
        assert client.get("/v1/runs?request_id=old-request", headers=authorized).json() == {"runs": []}
        assert client.get("/v1/runs?request_id=old-request", headers=AUTH).status_code == 401
        assert client.post("/v1/runs", headers=AUTH, json={"request_id": "old-request"}).status_code == 401


def test_real_webdav_get_rechecks_permission_before_returning_bytes(authorized, tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    store = IdentityStore(tmp_path / "home.sqlite3")
    admin = bearer(store.local_admin(rotate=True))
    device_id = store.authenticate(authorized["Authorization"].split()[1]).device_id
    calls = []

    class WebDAV(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(self.path)
            if len(calls) == 2:
                response = client.post(f"/admin/v1/devices/{device_id}/revoke", headers=admin)
                assert response.status_code == 200
            self.send_response(200)
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(b"audio")

    with HTTPServer(("127.0.0.1", 0), WebDAV) as server:
        monkeypatch.setenv("HOME_WEBDAV_URL", f"http://127.0.0.1:{server.server_port}/dav")
        monkeypatch.setenv("HOME_WEBDAV_USER", "test-user")
        monkeypatch.setenv("HOME_WEBDAV_PASSWORD", "test-secret")
        thread = Thread(target=server.serve_forever, daemon=True)
        with managed() as client:
            thread.start()
            try:
                assert client.get(AUDIO, headers=authorized).content == b"audio"
                denied = client.get(AUDIO, headers=authorized)
                assert denied.status_code == 401 and b"audio" not in denied.content
            finally:
                server.shutdown()
                thread.join()
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("legacy", ["managed"], indirect=True)
def test_record_id_cannot_alias_the_managed_archive(legacy, authorized, monkeypatch, tmp_path):
    root = tmp_path / "archive"
    directory = root / "managed-v1"
    directory.mkdir(parents=True)
    (directory / "another.wav").write_bytes(b"private")
    monkeypatch.setenv("HOME_ORIGINALS_DIR", str(root))
    with managed() as client:
        response = client.get("/v1/history/managed-v1/audio", headers=authorized)
        assert response.status_code == 404
