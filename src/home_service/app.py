import asyncio
import json
import logging
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.convertors import PathConvertor, register_url_convertor

from . import links, node_access
from .beebox import BeeBoxClient, BeeBoxError
from .brew import BrewClient, BrewError
from .config import Settings
from .essays import EssayStore, Essays, InvalidEssayRequest, parse_request
from .essays import view as essay_view
from .identity import bearer, gateway
from .login_watch import LoginWatch
from .notify import Notifier
from .originals import Originals, OriginalsError
from .pipeline import BEEBOX_MISSING, GRAPHIC_KINDS, Pipeline, StepFailed, Summarizer, image_files, no_summary
from .store import ALL_STEPS, PREFER_ASR, VIDEO_PREFERS, Store
from .summarizer import TYPES as SUMMARY_TYPES
from .summarizer import RecordingSummarizer, collected_of

# collect 结果里交给 Beer 的图文字段（以 brew 的 openapi.json 为准）。三个平台的字段不一样，缺的给 None：
# - 小红书（CollectResult）：note_id、desc（纯文字正文）、author_id、tags、counts（点赞、收藏、评论、分享）
# - 公众号（WechatResult）：account（公众号名称）、author（可空）、text（Markdown 正文）、images
# - X（XResult）：author（显示名）、username、text、images、quote（引用的帖子）、counts（点赞、转发、回复）
# text 里的配图是原地址，images 按正文顺序列出；files 的文件名 01.jpg… 的序号对应 images 的位置（从 1 起）
NOTE_FIELDS = ("platform", "note_id", "canonical_url", "title", "desc", "text", "author", "author_id", "account",
               "username", "published_at", "tags", "counts", "images", "quote")

# 链接提交的请求编号，由 Beer 生成
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
INVALID_REQUEST_ID = "request_id 只能是 1 到 128 位字母、数字、下划线或连字符"
INVALID_PREFER = "prefer 只能是 asr 或 platform"


class AnyTextConvertor(PathConvertor):
    """连斜杠、换行也收的路径参数：不合法的请求编号都走到接口里返回 400，
    不变成路由自己的 404（没有 error_code，Beer 会当成旧版 home）。"""

    regex = r"[\s\S]*"


register_url_convertor("anytext", AnyTextConvertor())

log = logging.getLogger(__name__)


def _error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "error_code": code}, status_code=status)


def source_of(rec: dict) -> dict:
    return json.loads(rec["source_info"]) if rec["source_info"] else {}


def direct_evidence(rec: dict) -> dict:
    """旧任务未保留解析时的作品编号，沿用原协议，让调用方逐字核对页面。"""
    resolved = json.loads(rec["resolved"] or "{}")
    if "work_id" not in resolved:
        return {}
    identity = resolved["work_id"]
    source = source_of(rec)
    verified = bool(
        identity and identity == links.resolved_work_id(rec["source_url"], resolved)
        and rec["asr_task_id"] and rec["asr_task_id"] == rec["asr_result_id"]
        and source.get("type") == "direct" and source.get("platform") == resolved["platform"]
        and source.get("page_url") == resolved["canonical_url"]
        and source.get("url") == resolved["video_url"]
    )
    if verified and resolved["kind"] == "mixed":
        collected = collected_of(rec)
        platform = resolved["platform"]
        verified = bool(
            rec["brew_job_id"] and collected.get("kind") == "mixed"
            and collected.get("platform") in (None, platform)
            and links.work_id(platform, collected.get("canonical_url")) == identity
            and (platform != "xiaohongshu" or collected.get("note_id") == identity)
        )
    return {"source_work_id": identity, "source_verified": verified}


def title_of(rec: dict) -> str:
    """列表和邮件里显示的名字：视频用 BeeBox 给的标题（转写完之前用原链接），录音用文件名。"""
    if rec["source_url"]:
        return (source_of(rec).get("title") or "").strip() or rec["source_url"]
    return rec["filename"]


def note_kind(rec: dict) -> str | None:
    """图文条目的类型（按 resolve 的结果）：小红书图文 image、混合 mixed；公众号文章、X 长文 article，
    X 普通帖 post，X 带视频又有配图的 mixed。视频和其他记录为 None。"""
    try:
        kind = json.loads(rec["resolved"] or "{}").get("kind")
    except ValueError:
        return None
    return kind if kind in (*GRAPHIC_KINDS, "mixed") else None


def kind_of(rec: dict) -> str:
    if note_kind(rec):
        return "note"
    return "video" if rec["source_url"] else "recording"


def view(rec: dict, originals: Originals | None = None) -> dict:
    """对外的录音视图：五步进度 + 汇总状态。视频链接任务也用这个视图，kind 为 video；
    图文（小红书图文、混合笔记，公众号文章、X 帖子）解析之后 kind 为 note。

    要先解析的链接（小红书，公众号、X）多一步「解析」；解析之前只有「提交链接」「解析」两步，之后再补上。
    """
    steps = rec["steps"]
    video = bool(rec["source_url"])
    if "failed" in steps.values():
        status = "failed"
    elif steps.get("store") == "done":
        status = "stored"
    elif steps.get("summarize") == "done":
        status = "ready"  # 结果已就绪，等 Beer 取回
    else:
        status = "processing"
    # 原件在 NAS 上的路径（Beer 写进素材条目）；没配 WebDAV 时退回本地路径
    if video:
        original_path = None  # 视频的音频不存 NAS
    elif originals is not None and originals.uses_webdav:
        original_path = originals.remote_path(rec["id"], rec["filename"])
    else:
        original_path = rec["original_path"]
    names = dict(ALL_STEPS) | ({"upload": "提交链接"} if video else {})
    source = source_of(rec)
    platform = links.match(rec["source_url"]) if video else None
    return {
        "id": rec["id"],
        "kind": kind_of(rec),
        # 图文类型：image（小红书图文、实况图）/ article（公众号文章、X 长文）/ post（X 普通帖）/
        # mixed（混合）；其他记录为 None
        "note_kind": note_kind(rec),
        "filename": rec["filename"],
        "title": title_of(rec),
        "source_url": rec["source_url"],
        # 平台清单里的 key 和中文名；录音和清单以外的旧记录为 None
        "platform": platform.key if platform else None,
        "platform_name": platform.name if platform else None,
        # 视频的作者、时长、文字来源（platform_manual / platform_auto / asr）；转写完之前为 None
        "author": source.get("author") if video else None,
        "duration_ms": source.get("duration_ms"),
        "text_source": source.get("text_source"),
        # 视频提交时选的文字来源（asr / platform；旧记录和录音为 None）。和 text_source 对照，
        # 能看出「选了平台字幕但视频没有字幕、实际走了本地转录」
        "prefer": rec["prefer"],
        "original_path": original_path,
        "status": status,
        "steps": [{"key": k, "name": names[k], "status": steps[k]} for k in names if k in steps],
        "progress": rec["progress"],
        "error_code": rec["error_code"],
        "error": rec["error"],
        # BeeBox 任务的公开状态与阶段（queued / running / succeeded / failed / cancelled；stage 如 transcribe）
        "job_status": rec["asr_status"],
        "stage": rec["asr_stage"],
        # 最近一次失败能否在 BeeBox 上从断点重试；不能时 /retry 会重新提交一个新任务
        "retryable": None if rec["retryable"] is None else bool(rec["retryable"]),
        "summary": rec["summary"],
        "summary_type": rec["summary_type"],
        "mail_error": rec["mail_error"],
        "created_at": rec["created_at"],
        "updated_at": rec["updated_at"],
    }


def create_app(
    settings: Settings | None = None,
    beebox_transport: httpx.AsyncBaseTransport | None = None,
    brew_transport: httpx.AsyncBaseTransport | None = None,
    summarizer: Summarizer | None = None,
    originals: Originals | None = None,
    notify_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    requires_summary = bool(settings.brew_base_url) if summarizer is None else summarizer is not no_summary
    store = Store(settings.db_path, requires_summary=requires_summary)
    notifier = Notifier(settings.notify_url, settings.notify_token, transport=notify_transport)
    beebox = login_watch = None
    if settings.beebox_base_url:
        beebox = BeeBoxClient(settings.beebox_base_url, settings.beebox_token, transport=beebox_transport,
                              mode=settings.beebox_access_mode, instance=settings.beebox_instance_id, ledger=store)
        login_watch = LoginWatch(store, notifier, f"{settings.beebox_base_url}/console")
    originals = originals or Originals(
        settings.originals_dir, settings.webdav_url, settings.webdav_user,
        settings.webdav_password, settings.webdav_root,
    )
    # 没配 Brew 时新录音只做转写，已受理任务由流水线按建单时的配置恢复。
    brew = None
    if settings.brew_base_url:
        brew = BrewClient(settings.brew_base_url, settings.brew_token,
                          mode=settings.brew_access_mode, instance=settings.brew_instance_id, ledger=store,
                          poll_interval=min(settings.poll_interval, 2.0), transport=brew_transport)
    if summarizer is None:
        summarizer = RecordingSummarizer(brew, notifier) if brew is not None else no_summary

    async def fetch_audio(rec: dict) -> Path:
        """本地暂存没了就从 NAS 取回原件（重试、重新提交时用）。"""
        return await originals.fetch(rec["id"], rec["filename"])

    pipeline = Pipeline(store, beebox, settings.poll_interval, summarizer, fetch_audio=fetch_audio,
                        on_health=login_watch.observe if login_watch else None, brew=brew)
    # essay 任务：转交 Brew；没配 Brew 时 POST /essays 返回 503
    essay_store = EssayStore(settings.db_path)
    essays = Essays(essay_store, brew, poll_interval=min(settings.poll_interval, 2.0)) if brew is not None else None

    def recording_view(rec: dict) -> dict:
        result = view(rec, originals)
        if result["status"] == "processing" and (missing := pipeline.missing_node(rec)):
            result["error_code"], result["error"] = missing
        return result

    async def beebox_health() -> dict | None:
        if beebox is None or login_watch is None:
            return None
        body = await beebox.health()
        if body is not None:
            try:
                await login_watch.observe(body)
            except Exception:  # noqa: BLE001 - 提醒出错不影响健康检查
                log.exception("处理 B 站登录状态时出错")
        return body

    async def brew_health() -> dict | None:
        return await brew.health() if brew is not None else None

    async def watch_health() -> None:
        while True:
            await beebox_health()
            await asyncio.sleep(settings.health_interval)

    nodes = {"brew": brew, "beebox": beebox}
    cleanup_statuses = {node: node_access.cleanup_status(client) for node, client in nodes.items()}

    async def drop_jobs(events):
        for node, job_id, event_id in events:
            if cleanup_statuses[node] != "unconfirmed":
                continue
            try:
                await nodes[node].delete_job(job_id, event_id=event_id)
            except (BeeBoxError, BrewError):
                log.warning("%s 未确认清理，已记录，按节点保留策略核对", node)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pipeline.resume_unfinished()
        essay_store.purge()
        if essays is not None:
            essays.resume_unfinished()
        watcher = None
        if beebox is not None and settings.health_interval > 0:
            watcher = asyncio.create_task(watch_health())
        yield
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await pipeline.shutdown()
        if essays is not None:
            await essays.shutdown()
        if beebox is not None:
            await beebox.aclose()
        await originals.aclose()
        if brew is not None:
            await brew.aclose()
        store.close()
        essay_store.close()

    app = FastAPI(title="家里服务")

    @app.middleware("http")
    async def require_key(request: Request, call_next):
        token = bearer(request)
        if not token or not secrets.compare_digest(token.encode(), settings.access_key.encode()):
            return _error(401, "UNAUTHORIZED", "缺少或错误的访问密钥")
        return await call_next(request)

    @app.get("/health")
    async def health():
        body, brew_body, nas_online = await asyncio.gather(beebox_health(), brew_health(), originals.healthy())
        windows = {"online": False} if body is None else {
            "online": bool(body.get("online")), "ready": bool(body.get("ready")),
            "version": body.get("version"), "bilibili_login": body.get("bilibili_login"),
        }
        if beebox is None:
            windows["configured"] = False
        if brew is None:
            brew_view = {"configured": False, "online": False}
        elif brew_body is None:
            brew_view = {"configured": True, "online": False}
        else:
            text_model = (brew_body.get("model") or {}).get("text") or {}
            brew_view = {
                "configured": True, "online": bool(brew_body.get("online")), "ready": bool(brew_body.get("ready")),
                "version": brew_body.get("version"), "model_reachable": text_model.get("reachable"),
            }
        return {
            "status": "ok",
            "machines": {
                "mac_mini": {"online": True},
                "windows": windows,
                "brew": brew_view,
                "nas": {"online": nas_online},
            },
        }

    @app.post("/recordings", status_code=201)
    async def upload(file: UploadFile = File(...)):
        if beebox is None:
            return _error(503, *BEEBOX_MISSING)
        rec_id = uuid.uuid4().hex
        filename = Path(file.filename or "recording").name

        async def chunks():
            while chunk := await file.read(1 << 20):
                yield chunk

        try:
            # 先落本地暂存，再推到 NAS；NAS 不可用就整条失败，和「断网不排队」一致
            target = await originals.save(rec_id, filename, chunks())
        except OriginalsError as e:
            return _error(503, "ORIGINALS_UNAVAILABLE", str(e))
        rec = store.create(rec_id, filename, target)
        pipeline.start(rec_id)
        return recording_view(rec)

    @app.get("/links/platforms")
    def link_platforms():
        """平台清单：链接规则的唯一出处，Beer 读它决定哪些链接交给 home。"""
        return links.public()

    def valid_request_id(value: object) -> bool:
        return isinstance(value, str) and REQUEST_ID.fullmatch(value) is not None

    def request_reply(request: dict):
        """已受理的编号对应任务的当前视图；任务删了返回 410。"""
        rec = store.get(request["recording_id"])
        if rec is None:
            return _error(410, "REQUEST_TASK_DELETED", "这个请求编号对应的任务已被删除")
        return JSONResponse(recording_view(rec) | {"request_id": request["request_id"]})

    def replay(request: dict, url: str, prefer: str):
        """同一个编号再次提交：参数相同返回原任务，不同返回 409。"""
        if (request["url"], request["prefer"]) != (url, prefer):
            return _error(409, "REQUEST_CONFLICT", "这个请求编号已用于另一条链接或另一种文字来源")
        return request_reply(request)

    @app.get("/links/requests/{request_id:anytext}")
    def get_link_request(request_id: str):
        """按请求编号核对任务：Beer 没收到 POST /links 的回执时用。"""
        if not valid_request_id(request_id):
            return _error(400, "INVALID_REQUEST_ID", INVALID_REQUEST_ID)
        request = store.get_link_request(request_id)
        return request_reply(request) if request else _error(404, "REQUEST_NOT_FOUND", "没有收到过这个请求编号")

    @app.post("/links", status_code=201)
    @app.post("/videos", status_code=201)  # 旧入口，保留为别名
    async def submit_link(payload: dict):
        """按链接提交：只收平台清单里的链接，由 home 决定走哪条流程。

        B 站、YouTube、知乎 zvideo 直接交给 BeeBox；小红书、公众号、X 先「解析」（Brew resolve）。
        默认本地转录，prefer=platform 时优先平台字幕（只对 B 站、YouTube 有用）。
        后面和录音走同一条流水线，进度在 /recordings 里看。
        带 request_id 时同一个编号只建一次任务；先查编号再看平台能不能用，已受理的不受配置变化影响。
        """
        url = payload.get("url")
        if not isinstance(url, str) or not url.strip():
            return _error(400, "INVALID_URL", "缺少链接 url")
        url = url.strip()
        # 文字来源：默认 asr 本地转录；用户明确要平台字幕才是 platform
        prefer = payload.get("prefer")
        if prefer is None:
            prefer = PREFER_ASR
        request_id = payload.get("request_id")
        if "request_id" in payload:
            if not valid_request_id(request_id):
                return _error(400, "INVALID_REQUEST_ID", INVALID_REQUEST_ID)
            if prefer not in VIDEO_PREFERS:
                return _error(400, "INVALID_PREFER", INVALID_PREFER)
            if request := store.get_link_request(request_id):
                return replay(request, url, prefer)
        platform = links.match(url)
        if platform is None:
            names = "、".join(p.name for p in links.PLATFORMS)
            return _error(400, "UNSUPPORTED_URL", f"这个链接不在平台清单里（支持 {names}，见 GET /links/platforms）")
        if platform.route == links.BEEBOX and beebox is None:
            return _error(503, *BEEBOX_MISSING)
        if platform.route == links.BREW and brew is None:
            return _error(503, "BREW_NOT_CONFIGURED",
                          f"没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN），不能处理{platform.name}链接")
        if prefer not in VIDEO_PREFERS:
            return _error(400, "INVALID_PREFER", INVALID_PREFER)
        rec_id = uuid.uuid4().hex
        if request_id is not None:
            request, created = store.create_link_request(request_id, rec_id, url, prefer,
                                                         resolve=platform.route == links.BREW)
            if not created:  # 查过之后被另一个连接抢先用了
                return replay(request, url, prefer)
            pipeline.start(rec_id)
            return recording_view(store.get(rec_id)) | {"request_id": request_id}
        rec = store.create(rec_id, url, "", source_url=url, prefer=prefer, resolve=platform.route == links.BREW)
        pipeline.start(rec_id)
        return recording_view(rec)

    @app.get("/recordings")
    def list_recordings(status: str | None = None):
        views = [recording_view(r) for r in store.all()]
        return {"recordings": [v for v in views if status is None or v["status"] == status]}

    @app.get("/recordings/{rec_id}")
    def get_recording(rec_id: str):
        rec = store.get(rec_id)
        return recording_view(rec) if rec else _error(404, "NOT_FOUND", "没有这条录音")

    @app.post("/recordings/{rec_id}/retry", status_code=202)
    async def retry(rec_id: str):
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        steps = rec["steps"]
        if "failed" not in steps.values():
            return _error(409, "NOT_FAILED", "这条录音没有失败的步骤")
        if pipeline.is_running(rec_id):
            # 混合笔记：一条分支失败了，另一条还在跑
            return _error(409, "STILL_RUNNING", "另一条分支还在跑，等它跑完再重试")
        if missing := pipeline.missing_node(rec):
            return _error(503, *missing)
        steps = {k: "pending" if v == "failed" else v for k, v in steps.items()}
        store.update(rec_id, steps=steps, error_code=None, error=None, retryable=None)
        pipeline.start(rec_id)
        return recording_view(store.get(rec_id))

    @app.delete("/recordings/{rec_id}", status_code=204)
    async def delete_recording(rec_id: str):
        """删除失败或已完成（ready / stored）的录音记录；还在处理的不删。
        NAS 上的原件不动，只清 Mac mini 上的本地暂存。"""
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        if view(rec)["status"] == "processing" or pipeline.is_running(rec_id):
            return _error(409, "STILL_RUNNING", "这条还在处理，等它完成或失败后再删")
        events = store.finish_recording(rec_id, cleanup_statuses, delete=True)
        await originals.drop(rec_id)
        await drop_jobs(events)
        return Response(status_code=204)

    @app.get("/recordings/{rec_id}/transcript")
    def transcript(rec_id: str):
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        if rec["steps"].get("summarize") != "done":
            return _error(409, "NOT_READY", "转写结果还没好")
        return {"id": rec_id, "filename": rec["filename"], "markdown": rec["transcript_md"],
                "srt": rec["transcript_srt"], "summary": rec["summary"],
                "summary_type": rec["summary_type"],
                # BeeBox 结果里的 source：text_source（asr / platform_manual / platform_auto）、标题、作者、时长、原链接
                "kind": kind_of(rec), "title": title_of(rec),
                "source_url": rec["source_url"], **direct_evidence(rec),
                "source": json.loads(rec["source_info"]) if rec["source_info"] else None,
                # 图文：正文和元数据、原图列表（取原图用 /recordings/{id}/files/{file_id}）、
                # 图上文字；其他记录为 None
                "note": note_of(rec), "image_text": rec["image_text"] if note_kind(rec) else None}

    def note_of(rec: dict) -> dict | None:
        collected = collected_of(rec)
        if not note_kind(rec) or not collected:
            return None
        files = [{k: f.get(k) for k in ("id", "filename", "content_type", "size_bytes")}
                 for f in image_files(collected)]
        return {"kind": note_kind(rec), **{k: collected.get(k) for k in NOTE_FIELDS}, "files": files}

    @app.get("/recordings/{rec_id}/files/{file_id}")
    async def note_file(rec_id: str, file_id: str):
        """图文的原图：转发 Brew collect 任务的文件。Beer 连不到 Brew，也不拿 Brew 的 token。"""
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        if not any(f["id"] == file_id for f in image_files(collected_of(rec))) or not rec["brew_job_id"]:
            return _error(404, "FILE_NOT_FOUND", "这条记录没有这张图")
        if brew is None:
            return _error(503, "BREW_NOT_CONFIGURED", "没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN）")
        try:
            r = await brew.file_content(rec["brew_job_id"], file_id)
        except BrewError as e:
            status = 404 if e.code in ("JOB_NOT_FOUND", "FILE_NOT_FOUND") else 502
            return _error(status, e.code, e.message)
        return Response(r.content, media_type=r.headers.get("content-type") or "application/octet-stream")

    @app.post("/recordings/{rec_id}/resummarize")
    async def resummarize(rec_id: str, payload: dict):
        """按指定类型重做摘要，覆盖原摘要；文字稿和 srt 一个字节都不动。"""
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        summary_type = payload.get("type")
        if summary_type not in SUMMARY_TYPES:
            return _error(400, "TYPE_INVALID", "type 只能是 " + " / ".join(SUMMARY_TYPES))
        if rec["steps"].get("summarize") != "done":
            return _error(409, "NOT_READY", "转写结果还没好")
        if summarizer is no_summary:
            return _error(503, "SUMMARY_UNAVAILABLE", "没有配置 HOME_BREW_BASE_URL / HOME_BREW_TOKEN，不能重新总结")
        try:
            fields = await summarizer(rec, type_=summary_type)
        except StepFailed as e:
            return _error(502, e.code, e.message)
        store.update(rec_id, **fields)
        return recording_view(store.get(rec_id))

    @app.post("/recordings/{rec_id}/stored")
    async def confirm_stored(rec_id: str):
        """Beer 把结果写进内容库后确认，五步进度的「入库」完成。"""
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        if rec["steps"].get("summarize") != "done":
            return _error(409, "NOT_READY", "转写结果还没好")
        if direct_evidence(rec).get("source_verified") is False:
            return _error(409, "SOURCE_MISMATCH", "无法核对视频和提交链接的来源，已保留任务")
        events = store.finish_recording(rec_id, cleanup_statuses, delete=False)
        # 入库后原件只留在 NAS，本地暂存可以清掉（播放时再取回）
        await originals.drop(rec_id)
        await drop_jobs(events)
        return recording_view(store.get(rec_id))

    @app.get("/recordings/{rec_id}/audio")
    async def download_original(rec_id: str):
        rec = store.get(rec_id)
        if not rec:
            return _error(404, "NOT_FOUND", "没有这条录音")
        if rec["source_url"]:
            return _error(404, "NO_AUDIO", "视频的音频不存 NAS，到原链接观看")
        try:
            path = await originals.fetch(rec_id, rec["filename"])
        except OriginalsError as e:
            return _error(503, "ORIGINALS_UNAVAILABLE", str(e))
        return FileResponse(path, filename=rec["filename"])

    @app.post("/essays", status_code=201)
    async def create_essay(payload: dict):
        """提交一篇 essay：转交 Brew 的 essay 任务，在后台等结果，进度用 GET /essays/{id} 看。"""
        if essays is None:
            return _error(503, "BREW_NOT_CONFIGURED", "没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN），不能写 essay")
        try:
            prompt, avoid_titles = parse_request(payload)
        except InvalidEssayRequest as e:
            return _error(400, "INVALID_REQUEST", str(e))
        essay_store.purge()
        row = essay_store.create(prompt, avoid_titles)
        essays.start(row["id"])
        return essay_view(row)

    @app.get("/essays/{essay_id}")
    def get_essay(essay_id: str):
        row = essay_store.get(essay_id)
        return essay_view(row) if row else _error(404, "NOT_FOUND", "没有这篇 essay（可能已过 7 天保留期）")

    @app.delete("/essays/{essay_id}", status_code=204)
    async def delete_essay(essay_id: str):
        """停止本地跟进并删记录。远端任务可能继续，清理另记。"""
        row = essay_store.get(essay_id)
        if row is None:
            return _error(404, "NOT_FOUND", "没有这篇 essay")
        if essays is not None:
            await essays.remove(essay_id)
        else:
            essay_store.delete(essay_id, cleanup_statuses["brew"])
        return Response(status_code=204)

    return gateway(app, settings, lifespan)
