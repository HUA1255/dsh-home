"""假的 Brew（`/v1` 接口的子集），供 Brew 客户端和摘要测试使用。契约以 brew 仓库的 openapi.json 为准。

测试通过属性控制场景：
- script：每个新任务在 GET /v1/jobs/{id} 时依次返回的公开状态（最后一个保持不变）
- fail_code / fail_retryable：任务失败时的 error_code 与 retryable
- reply_type / reply_markdown：摘要结果；reply_type 为 None 时用请求里的 type，没有就是「会议」
- model_reachable：/v1/health 里文本模型是否可达
- submitted：每次提交收到的请求体（按顺序）
- requests：(方法, 路径) 列表；deleted：被删掉的任务 id
- resolve_replies：POST /v1/resolve 依次返回的结果（用到最后一个保持不变）；resolve_reply(...) 拼一份
- resolve_error：(HTTP 状态码, error_code)，设了就让 resolve 返回这个错误
- resolved：每次 resolve 收到的 url（按顺序）
- kind_scripts：{任务 kind: [状态序列, ...]}，这种任务每新建一个就取走一份（取完了用 script）；
  kind_fail_codes：{任务 kind: error_code}，这种任务失败时的错误码（没有就用 fail_code）
- collect_reply：collect 任务的结果（以 brew/collect.py 的 collect_note 为准）；collect_result(...) 拼一份。
  公众号、X用 wechat_article(...)、x_post(...) 拼解析结果，加 graphic_files(...) 就是 collect 结果
  结果里 files 的 id、download_url 按任务改写；文件内容是 file_bytes(filename)
- read_images_material：read_images 任务结果里的 material
- collect_gone：为 True 时提交 read_images 一律报 JOB_NOT_FOUND（collect 任务过了保留期）
- essay_reply：essay 任务的结果（brew 的 EssayResult）；essay_result(...) 拼一份
"""

import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

TOKEN = "brew-test-token"
SUMMARY = "## 结论\n\n录音分页开始做了。"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error(status: int, detail: str, code: str, stage: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "error_code": code, "stage": stage}, status_code=status)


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


def essay_result(**extra) -> dict:
    """一份 essay 结果（brew 的 EssayResult）：正文用 [n] 标出处，references 只列引用过的网页。"""
    return {"kind": "essay", "title": "深海里的鲸落",
            "markdown": "鲸死后沉到海底，能养活一整个生态群落几十年 [1]。其中的骨食蠕虫没有嘴 [2]。",
            "references": [
                {"n": 1, "title": "Whale fall", "url": "https://en.wikipedia.org/wiki/Whale_fall",
                 "site": "Wikipedia", "author": None, "published_at": None, "accessed_at": "2026-12-14"},
                {"n": 2, "title": "Osedax: bone-eating worms", "url": "https://www.mbari.org/osedax",
                 "site": "MBARI", "author": "Robert Vrijenhoek", "published_at": "2004-07-30",
                 "accessed_at": "2026-12-14"},
            ]} | extra


class FakeBrew:
    def __init__(self):
        self.script = ["queued", "running", "succeeded"]
        self.fail_code = "MODEL_UPSTREAM_ERROR"
        self.fail_retryable = True
        self.reply_type: str | None = None
        self.reply_markdown = SUMMARY
        self.model_reachable = True
        self.submitted: list[dict] = []
        self.jobs: dict[str, dict] = {}
        self.deleted: list[str] = []
        self.requests: list[tuple[str, str]] = []
        self.headers: list[dict] = []
        self.resolve_replies: list[dict] = [resolve_reply()]
        self.resolve_error: tuple[int, str] | None = None
        self.resolved: list[str] = []
        self.kind_scripts: dict[str, list[list[str]]] = {}
        self.kind_fail_codes: dict[str, str] = {}
        self.collect_reply = collect_result()
        self.result_job_id: str | None = None  # 模拟返回别的任务的结果
        self.read_images_material = MATERIAL
        self.read_source_job_id: str | None = None
        self.collect_gone = False
        self.essay_reply = essay_result()
        self.app = self._build()

    def submitted_of(self, kind: str) -> list[dict]:
        return [p for p in self.submitted if p.get("kind") == kind]

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p in self.requests if m == method and p.startswith(path))

    def _status(self, job: dict) -> str:
        return job["seq"][min(job["step"], len(job["seq"]) - 1)]

    def _view(self, job: dict) -> dict:
        status = self._status(job)
        failed = status == "failed"
        return {
            "id": job["id"], "kind": job["payload"]["kind"], "status": status,
            "stage": {"queued": "queued", "running": "summarize"}.get(status, status),
            "progress": 1.0 if status == "succeeded" else 0.0,
            "error": "upstream exploded" if failed else None,
            "error_code": self.kind_fail_codes.get(job["payload"]["kind"], self.fail_code) if failed else None,
            "retryable": self.fail_retryable if failed else False,
            "created_at": job["created_at"], "updated_at": _now(), "completed_at": None,
        }

    def _build(self) -> FastAPI:
        app = FastAPI()
        fake = self

        @app.middleware("http")
        async def auth(request: Request, call_next):
            fake.requests.append((request.method, request.url.path))
            fake.headers.append(dict(request.headers))
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return _error(401, "The supplied Bearer token is invalid", "AUTH_INVALID_TOKEN", "auth")
            return await call_next(request)

        @app.get("/v1/health")
        def health():
            return {"online": True, "ready": True, "version": "1.0.0", "commit": "abc1234",
                    "model": {"text": {"model": "deepseek-v4.1-flash", "reachable": fake.model_reachable},
                              "vision": {"model": "qwen-vl-max", "configured": True}},
                    "queue": {"length": 0, "current_job_id": None},
                    "xiaohongshu": {"cookie_source": "guest"}}

        @app.post("/v1/resolve")
        async def resolve(payload: dict):
            fake.resolved.append(payload.get("url"))
            if fake.resolve_error is not None:
                status, code = fake.resolve_error
                return _error(status, "resolve failed", code, "resolve")
            n = len(fake.resolved) - 1
            return fake.resolve_replies[min(n, len(fake.resolve_replies) - 1)]

        @app.post("/v1/jobs", status_code=201)
        async def create(payload: dict):
            kind = payload.get("kind")
            if kind == "summary":
                materials = payload.get("materials") or []
                if not materials or any(not m.get("content") for m in materials):
                    return _error(422, "materials 至少一份且不能为空", "INVALID_REQUEST", "validation")
            elif kind == "collect":
                if not payload.get("url"):
                    return _error(422, "url 必填", "INVALID_REQUEST", "validation")
            elif kind == "read_images":
                source = fake.jobs.get(payload.get("source_job_id") or "")
                if source is None or fake.collect_gone:
                    return _error(404, "任务不存在", "JOB_NOT_FOUND", "job")
                if source["payload"]["kind"] != "collect" or fake._status(source) != "succeeded":
                    return _error(422, "来源任务尚未成功完成", "INVALID_REQUEST", "validation")
                if not any(f["content_type"].startswith("image/") for f in source["files"]):
                    return _error(422, "来源任务没有可读的图片", "INVALID_REQUEST", "validation")
            elif kind == "essay":
                if len(payload.get("prompt") or "") > 200 or len(payload.get("avoid_titles") or []) > 100:
                    return _error(422, "prompt 或 avoid_titles 超长", "INVALID_REQUEST", "validation")
            else:
                return _error(400, "unsupported kind", "UNSUPPORTED_KIND", "validation")
            scripts = fake.kind_scripts.get(kind) or []
            seq = scripts.pop(0) if scripts else list(fake.script)
            job = {"id": uuid.uuid4().hex, "payload": payload, "seq": seq, "step": 0,
                   "created_at": _now(), "files": []}
            if kind == "collect":
                job["files"] = [f | {"id": f"{job['id']}-{f['id']}",
                                     "download_url": f"/v1/jobs/{job['id']}/files/{job['id']}-{f['id']}/content"}
                                for f in fake.collect_reply["files"]]
            fake.jobs[job["id"]] = job
            fake.submitted.append(payload)
            return fake._view(job)

        @app.get("/v1/jobs/{job_id}")
        def get_job(job_id: str):
            job = fake.jobs.get(job_id)
            if job is None:
                return _error(404, f"Job {job_id} not found", "JOB_NOT_FOUND", "jobs")
            view = fake._view(job)
            job["step"] += 1
            return view

        @app.get("/v1/jobs/{job_id}/result")
        def result(job_id: str):
            job = fake.jobs.get(job_id)
            if job is None:
                return _error(404, f"Job {job_id} not found", "JOB_NOT_FOUND", "result")
            if fake._status(job) != "succeeded":
                return _error(409, "job has not succeeded", "JOB_NOT_SUCCEEDED", "result")
            kind = job["payload"]["kind"]
            if kind == "collect":
                body = fake.collect_reply | {"files": job["files"]}
            elif kind == "read_images":
                source = fake.jobs.get(job["payload"]["source_job_id"]) or {"files": []}
                images = [f for f in source["files"] if f["content_type"].startswith("image/")]
                body = {"source_job_id": fake.read_source_job_id or job["payload"]["source_job_id"],
                        "images": [{"file_id": f["id"], "filename": f["filename"], "text": "", "description": ""}
                                   for f in images],
                        "material": fake.read_images_material}
            elif kind == "essay":
                body = fake.essay_reply
            else:
                body = {"type": fake.reply_type or job["payload"].get("type") or "会议",
                        "markdown": fake.reply_markdown}
            return {"job_id": fake.result_job_id or job_id, "status": "succeeded", "kind": kind, "result": body}

        @app.get("/v1/jobs/{job_id}/files/{file_id}/content")
        def file_content(job_id: str, file_id: str):
            job = fake.jobs.get(job_id)
            if job is None:
                return _error(404, "任务不存在", "JOB_NOT_FOUND", "file")
            record = next((f for f in job["files"] if f["id"] == file_id), None)
            if record is None:
                return _error(404, "文件不存在", "FILE_NOT_FOUND", "file")
            return Response(file_bytes(record["filename"]), media_type=record["content_type"])

        @app.delete("/v1/jobs/{job_id}", status_code=204)
        def delete(job_id: str):
            if fake.jobs.pop(job_id, None) is None:
                return _error(404, f"Job {job_id} not found", "JOB_NOT_FOUND", "delete")
            fake.deleted.append(job_id)
            return Response(status_code=204)

        return app
