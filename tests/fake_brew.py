"""合成的 Brew 解析与图文响应。"""

from datetime import datetime, timezone


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


NOTE_URL = "https://www.xiaohongshu.com/explore/68a1b2c3d4e5f60718293a4b?xsec_token=abc"


def resolve_reply(kind: str = "video", video_url: str | None = "https://sns-video.example/v1.mp4", **extra) -> dict:
    """一份 /v1/resolve 结果（字段以 brew 的 ResolveResponse 为准）。"""
    return {"platform": "xiaohongshu", "kind": kind, "canonical_url": NOTE_URL, "title": "周末散步",
            "author": "小林", "published_at": "2025-11-24T16:00:00+00:00", "tags": ["散步"],
            "counts": {"liked": 1, "collected": 2, "commented": 3, "shared": 4},
            "video_url": video_url if kind != "image" else None} | extra


DESC = "周末去江边散步。#散步[话题]#"
MATERIAL = "## 图 1\n文字：江边的风\n内容：江边步道\n\n## 图 2\n文字：（无）\n内容：日落"


def file_bytes(filename: str) -> bytes:
    return f"bytes-of-{filename}".encode()


def collect_result(kind: str = "image", files: tuple[tuple[str, str], ...] | None = None, **extra) -> dict:
    """一份 collect 结果。files 是 (filename, content_type)；默认两张图加一段实况视频。"""
    if files is None:
        files = (("01.jpg", "image/jpeg"), ("02.webp", "image/webp"), ("02-live.mp4", "video/mp4"))
    return {"note_id": "68a1b2c3d4e5f60718293a4b", "canonical_url": NOTE_URL, "kind": kind,
            "title": "周末散步", "desc": DESC, "author": "小林", "author_id": "u123",
            "published_at": "2025-11-24T16:00:00+00:00", "tags": ["散步", "城市"],
            "counts": {"liked": 1200, "collected": 34, "commented": 5, "shared": 3},
            "video_url": "https://sns-video.example/v1.mp4" if kind == "mixed" else None,
            "files": [{"id": f"file-{i}", "filename": name, "content_type": ctype, "size_bytes": 10,
                       "sha256": "0" * 64, "created_at": _now(), "download_url": ""}
                      for i, (name, ctype) in enumerate(files)]} | extra


WECHAT_URL = "https://mp.weixin.qq.com/s/AbC-dEf_123xyz"
WECHAT_IMAGES = ["https://mmbiz.qpic.cn/a/1.jpg", "https://mmbiz.qpic.cn/a/2.png"]
WECHAT_TEXT = (f"## 第一节\n\n开头一段。\n\n![]({WECHAT_IMAGES[0]})\n\n中间一段。\n\n"
               f"![]({WECHAT_IMAGES[1]})\n\n结尾。")
X_URL = "https://x.com/jack/status/20"
X_IMAGES = ["https://pbs.twimg.com/media/a.jpg?name=orig"]
X_TEXT = "今天的落日\n真好看"


def wechat_article(**extra) -> dict:
    """一份公众号解析结果（brew 的 WechatArticle）。"""
    return {"platform": "wechat", "kind": "article", "canonical_url": WECHAT_URL, "title": "一篇公众号文章",
            "account": "某某公众号", "author": None, "published_at": "2026-12-01T08:00:00+08:00",
            "text": WECHAT_TEXT, "images": list(WECHAT_IMAGES), "video_url": None} | extra


def x_post(kind: str = "post", **extra) -> dict:
    """一份 X 解析结果（brew 的 XPost）。kind 为 video / mixed 时带 video_url。"""
    images = [] if kind == "video" else list(X_IMAGES)
    return {"platform": "x", "kind": kind, "canonical_url": X_URL, "title": None, "author": "Jack",
            "username": "jack", "published_at": "2026-12-02T10:00:00+00:00", "text": X_TEXT, "images": images,
            "quote": None, "counts": {"liked": 5, "shared": 1, "commented": 2},
            "video_url": "https://video.twimg.com/v.mp4" if kind in ("video", "mixed") else None} | extra


def graphic_files(images: list[str]) -> list[dict]:
    """collect 下载的配图：文件名按 images 的位置编号（brew/collect.py 的 filename_for）。"""
    return [{"id": f"file-{i}", "filename": f"{i:02d}.jpg", "content_type": "image/jpeg", "size_bytes": 10,
             "sha256": "0" * 64, "created_at": _now(), "download_url": ""} for i in range(1, len(images) + 1)]
