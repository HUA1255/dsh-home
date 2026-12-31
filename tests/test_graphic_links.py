"""公众号文章、X 帖子：先让 Brew 解析，article / post 采集图文，X 的 video / mixed 用直链交给 BeeBox。

契约以 brew 的 openapi.json 为准（WechatArticle / WechatResult、XPost / XResult）。
"""

import pytest

from .conftest import AUTH, settled, wait_for
from .fake_brew import (
    MATERIAL,
    WECHAT_IMAGES,
    WECHAT_TEXT,
    WECHAT_URL,
    X_IMAGES,
    X_TEXT,
    X_URL,
    graphic_files,
    wechat_article,
    x_post,
)
from .test_summary import (  # noqa: F401 - pytest 夹具
    fake_brew,
    fake_mail,
    notify_settings,
    start_home,
    summary_settings,
)

X_ARTICLE_TEXT = "# 小标题一\n\n第一段。\n\n![图一](https://pbs.twimg.com/media/a.jpg?name=orig)\n\n# 小标题二\n\n第二段。"


@pytest.fixture
def client(summary_settings, fake_beebox, fake_brew):  # noqa: F811
    with start_home(summary_settings, fake_beebox, fake_brew) as c:
        yield c


def submit(client, url):
    r = client.post("/links", headers=AUTH, json={"url": url})
    assert r.status_code == 201, r.text
    return r.json()


def ready(rec):
    return settled(rec) and rec["status"] == "ready"


def graphic(fake_brew, reply):
    """让假 Brew 的 resolve 和 collect 都返回这一份（collect 另带按 images 编号的 files）。"""
    fake_brew.resolve_replies = [reply]
    fake_brew.collect_reply = reply | {"files": graphic_files(reply["images"])}


def test_wechat_article_is_collected_read_and_summarized(client, fake_beebox, fake_brew):
    graphic(fake_brew, wechat_article())
    created = submit(client, WECHAT_URL + "?scene=1")
    assert created["platform"] == "wechat" and created["platform_name"] == "公众号"
    assert [s["name"] for s in created["steps"]] == ["提交链接", "解析"]

    r = wait_for(client, created["id"], ready)
    assert r["kind"] == "note" and r["note_kind"] == "article"
    assert [s["name"] for s in r["steps"]] == ["提交链接", "解析", "抓取", "读图", "摘要", "入库"]
    # 公众号没写作者时用公众号名称
    assert r["title"] == "一篇公众号文章" and r["author"] == "某某公众号"
    assert fake_beebox.count("POST", "/v1/jobs") == 0
    # 公众号抓取用原链接，不用 Brew 拼的 canonical_url（sn 可能取错）
    assert fake_brew.submitted_of("collect") == [{"kind": "collect", "url": WECHAT_URL + "?scene=1"}]
    [summary] = fake_brew.submitted_of("summary")
    assert summary == {"kind": "summary", "type": "图文",
                       "materials": [{"kind": "text", "content": WECHAT_TEXT}, {"kind": "ocr", "content": MATERIAL}],
                       "background": {"title": "一篇公众号文章", "author": "某某公众号"}}

    t = client.get(f"/recordings/{r['id']}/transcript", headers=AUTH).json()
    note = t["note"]
    assert note["kind"] == "article" and note["platform"] == "wechat"
    assert note["text"] == WECHAT_TEXT and note["images"] == WECHAT_IMAGES
    assert note["account"] == "某某公众号" and note["author"] is None
    assert note["published_at"] == "2026-12-01T08:00:00+08:00"
    # 小红书才有的字段为空，不报错
    assert note["desc"] is None and note["tags"] is None and note["note_id"] is None and note["counts"] is None
    assert [f["filename"] for f in note["files"]] == ["01.jpg", "02.jpg"]
    assert t["image_text"] == MATERIAL


def test_x_post_with_images_is_a_graphic_note(client, fake_beebox, fake_brew):
    graphic(fake_brew, x_post("post"))
    created = submit(client, X_URL)
    assert created["platform"] == "x"
    r = wait_for(client, created["id"], ready)
    assert r["kind"] == "note" and r["note_kind"] == "post"
    assert [s["key"] for s in r["steps"]] == ["upload", "resolve", "collect", "read_images", "summarize", "store"]
    # 普通帖没有标题：取正文第一行
    assert r["title"] == "今天的落日" and r["author"] == "Jack"
    assert fake_beebox.count("POST", "/v1/jobs") == 0
    [summary] = fake_brew.submitted_of("summary")
    assert summary["materials"][0] == {"kind": "text", "content": X_TEXT}

    note = client.get(f"/recordings/{r['id']}/transcript", headers=AUTH).json()["note"]
    assert note["username"] == "jack" and note["images"] == X_IMAGES and note["counts"]["liked"] == 5
    assert note["title"] is None and note["quote"] is None


def test_x_post_without_images_skips_reading(client, fake_brew):
    graphic(fake_brew, x_post("post", images=[]))
    r = wait_for(client, submit(client, X_URL)["id"], ready)
    assert [s["key"] for s in r["steps"]] == ["upload", "resolve", "collect", "summarize", "store"]
    assert fake_brew.submitted_of("read_images") == []
    assert fake_brew.submitted_of("summary")[0]["materials"] == [{"kind": "text", "content": X_TEXT}]


def test_x_quote_is_part_of_the_summary_material(client, fake_brew):
    graphic(fake_brew, x_post("post", images=[], quote={"author": "Ann", "username": "ann", "text": "原帖\n两行"}))
    wait_for(client, submit(client, X_URL)["id"], ready)
    text = fake_brew.submitted_of("summary")[0]["materials"][0]["content"]
    assert text == f"{X_TEXT}\n\n引用Ann的帖子：\n\n> 原帖\n> 两行"


def test_x_article_keeps_markdown_and_title(client, fake_brew):
    graphic(fake_brew, x_post("article", title="一篇长文", text=X_ARTICLE_TEXT))
    r = wait_for(client, submit(client, X_URL)["id"], ready)
    assert r["note_kind"] == "article" and r["title"] == "一篇长文"
    note = client.get(f"/recordings/{r['id']}/transcript", headers=AUTH).json()["note"]
    assert note["text"] == X_ARTICLE_TEXT


def test_x_video_post_is_transcribed_from_direct_link(client, fake_beebox, fake_brew):
    fake_brew.resolve_replies = [x_post("video")]
    created = submit(client, X_URL)
    r = wait_for(client, created["id"], ready)
    assert r["kind"] == "video" and r["note_kind"] is None
    assert [s["name"] for s in r["steps"]] == ["提交链接", "解析", "排队", "转写", "摘要", "入库"]
    assert fake_beebox.sources == [{"type": "direct", "url": "https://video.twimg.com/v.mp4",
                                    "title": "今天的落日", "author": "Jack", "platform": "x", "page_url": X_URL}]
    assert fake_brew.submitted_of("collect") == []
    assert fake_brew.submitted_of("summary")[-1]["type"] == "视频"
    t = client.get(f"/recordings/{r['id']}/transcript", headers=AUTH).json()
    assert t["note"] is None and t["markdown"]
    assert t["source_verified"] is True and t["source_work_id"] == "20"


def test_x_mixed_post_runs_both_branches(client, fake_beebox, fake_brew):
    graphic(fake_brew, x_post("mixed"))
    r = wait_for(client, submit(client, X_URL)["id"], ready)
    assert r["kind"] == "note" and r["note_kind"] == "mixed"
    assert [s["key"] for s in r["steps"]] == [
        "upload", "resolve", "collect", "read_images", "queue", "transcribe", "summarize", "store"]
    assert len(fake_beebox.sources) == 1
    [summary] = fake_brew.submitted_of("summary")
    assert [m["kind"] for m in summary["materials"]] == ["transcript", "text", "ocr"]
    t = client.get(f"/recordings/{r['id']}/transcript", headers=AUTH).json()
    assert t["source_verified"] is True and t["source_work_id"] == "20"


def test_wechat_notification_names_the_article(summary_settings, fake_beebox, fake_brew, fake_mail):  # noqa: F811
    graphic(fake_brew, wechat_article())
    with start_home(notify_settings(summary_settings), fake_beebox, fake_brew, fake_mail=fake_mail) as c:
        wait_for(c, submit(c, WECHAT_URL)["id"], ready)
    [sent] = fake_mail.sent
    assert sent["subject"] == "公众号文章已整理：一篇公众号文章"
    assert fake_mail.info()["来源"] == "公众号"


def test_wechat_unsupported_link_is_not_retryable(client, fake_brew):
    fake_brew.resolve_error = (400, "UNSUPPORTED_URL")
    r = wait_for(client, submit(client, WECHAT_URL)["id"], settled)
    assert r["status"] == "failed" and r["error_code"] == "UNSUPPORTED_URL" and r["retryable"] is False
