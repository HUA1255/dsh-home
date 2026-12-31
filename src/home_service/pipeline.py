"""转录调度：就绪检查 → 提交到 BeeBox → 跟进 → 导出 md/srt → 摘要。

每一步开始和结束都落库；失败的那一步记为 failed，重试时从这一步接着做。
「入库」一步由 Beer 取回结果后确认（POST /recordings/{id}/stored），不在这里推进。

BeeBox 任务只有五种公开状态（queued / running / succeeded / failed / cancelled）。
重试时：任务失败且 retryable → 让 BeeBox 从断点接着跑；否则（不可重试、已取消、
BeeBox 上已没有这个任务）→ 重新提交一个新任务。

要先解析的链接（小红书，公众号、X）在排队之前多一步「解析」：调 Brew 的 resolve，按 kind 补上后面的步骤。
- 视频（小红书视频笔记、X 视频帖）：用 video_url 以 source.type="direct" 交给 BeeBox。直链过期时 BeeBox
  报可重试的下载错误，这时重新解析一次、用新地址再提交一次。
- 图文（小红书 image，包括实况图；公众号文章、X 长文 article 和 X 普通帖 post）：Brew 的「抓取」
  （collect）→「读图」（read_images）→ 摘要。解析结果说明没有配图（images 为空）时不加「读图」一步。
- 混合（小红书混合笔记、带视频又有配图的 X 帖子）：「抓取 → 读图」和「排队 → 转写」两条分支同时跑，
  都成功后一次摘要。一条失败时另一条照样跑完；重试只把失败的步骤改回待做，做完的步骤跳过，所以只重跑失败的那条分支。

collect 任务做完后不删：Beer 取原图（GET /recordings/{id}/files/{file_id}）要用，入库后才删。
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from . import links
from .brew import BrewClient, BrewError

from .beebox import (
    CANCELLED,
    FAILED,
    QUEUED,
    SUCCEEDED,
    TERMINAL_FAILURES,
    BeeBoxClient,
    BeeBoxError,
    JobGone,
    hint,
)
from .store import Store

log = logging.getLogger(__name__)

# 摘要扩展点：拿到录音记录（含 transcript_md），返回要保存的字段（如 {"summary": ...}）。
# 默认实现见 summarizer.py（提交给 Brew 生成）；重新总结时会带 type_=<类型> 调用。
Summarizer = Callable[..., Awaitable[dict]]
HealthObserver = Callable[[dict], Awaitable[None]]
# 解析扩展点：Brew 的 POST /v1/resolve；没配 Brew 时为 None
Resolver = Callable[[str], Awaitable[dict]]

# 解析后按 kind 补上的步骤。
# 原来给 X 用的退回码 NO_VIDEO_IN_POST 已移除：X 改由 Brew 解析，没有视频的帖子按图文采集
VIDEO_STEPS = ["queue", "transcribe", "summarize", "store"]
IMAGE_STEPS = ["collect", "read_images", "summarize", "store"]
TEXT_STEPS = ["collect", "summarize", "store"]  # 没有配图的公众号文章、X 帖子：不读图
# 走图文步骤的 kind：小红书图文 image；公众号文章、X 长文 article；X 普通帖 post
GRAPHIC_KINDS = ("image", "article", "post")
MIXED_STEPS = ["collect", "read_images", "queue", "transcribe", "summarize", "store"]
# Brew 上 collect 任务没了（被删或过了保留期）：读图、取原图都要重新抓取
COLLECT_GONE = ("JOB_NOT_FOUND", "FILE_NOT_FOUND")
# 直链下载失败的错误码（BeeBox 对过期、4xx、5xx 和超时都报这两个，可重试）：重新解析一次再提交
DIRECT_DOWNLOAD_FAILURES = ("DOWNLOAD_NETWORK_ERROR", "DOWNLOAD_TIMEOUT")
BEEBOX_MISSING = ("BEEBOX_NOT_CONFIGURED", "没有配置 BeeBox（HOME_BEEBOX_BASE_URL / HOME_BEEBOX_TOKEN），不能转写")
TITLE_MAX = 40  # X 普通帖没有标题：取正文开头这么多字


def display_of(result: dict) -> dict:
    """解析、抓取结果里给列表和邮件显示的标题、作者。

    公众号的 author 可以为空，这时用公众号名称 account；X 普通帖没有 title，用正文第一行（去掉 Markdown 记号），
    正文也没有就写「@用户名 的帖子」。都没有的字段不给。
    """
    def text(key: str) -> str:
        value = result.get(key)
        return value.strip() if isinstance(value, str) else ""

    title, author = text("title"), text("author") or text("account")
    if not title:
        line = next((ln.strip() for ln in text("text").splitlines()
                     if ln.strip() and not ln.strip().startswith("![")), "")
        line = line.lstrip("#>-* ").strip()
        if line:
            title = line if len(line) <= TITLE_MAX else line[:TITLE_MAX] + "…"
        elif text("username"):
            title = f"@{text('username')} 的帖子"
    return {k: v for k, v in (("title", title), ("author", author)) if v}


def image_files(collected: dict) -> list[dict]:
    """collect 结果里的图片文件（按 Brew 给的顺序）；实况图的短视频（video/*）不算。"""
    files = collected.get("files") if isinstance(collected, dict) else None
    return [f for f in files or [] if isinstance(f, dict) and isinstance(f.get("id"), str)
            and str(f.get("content_type") or "").startswith("image/")]


async def no_summary(rec: dict) -> dict:
    return {}


async def _ignore_health(body: dict) -> None:
    return None


class StepFailed(Exception):
    def __init__(self, code: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


class Pipeline:
    def __init__(self, store: Store, beebox: BeeBoxClient | None, poll_interval: float, summarizer: Summarizer = no_summary,
                 fetch_audio: Callable[[dict], Awaitable[Path]] | None = None,
                 on_health: HealthObserver | None = None, brew: BrewClient | None = None,
                 resolver: Resolver | None = None):
        self.store, self.beebox, self.poll_interval, self.summarizer = store, beebox, poll_interval, summarizer
        # 小红书解析、抓取、读图都交给 Brew；没配 Brew 时为 None
        self.brew = brew
        self.resolver = resolver or (brew.resolve if brew is not None else None)
        # 本地暂存被清掉之后（原件只在 NAS 上），提交前用它把原件取回来
        self.fetch_audio = fetch_audio
        # 每次读到 BeeBox 的 /v1/health 都交给它（B 站登录失效提醒）
        self.on_health = on_health or _ignore_health
        self._tasks: dict[str, asyncio.Task] = {}
        # 每条录音同一轮的排队、转写共用一次直链刷新机会。
        self._refreshed: set[str] = set()

    def is_running(self, rec_id: str) -> bool:
        task = self._tasks.get(rec_id)
        return task is not None and not task.done()

    def start(self, rec_id: str) -> None:
        if not self.is_running(rec_id):
            self._tasks[rec_id] = asyncio.create_task(self._run(rec_id))

    def missing_node(self, rec: dict) -> tuple[str, str] | None:
        """按未完成的步骤判断能否继续，保留原步骤和远端任务号。"""
        unfinished = {k for k, status in rec["steps"].items() if status != "done"}
        if self.beebox is None and unfinished.intersection(("queue", "transcribe")):
            return BEEBOX_MISSING
        if (("resolve" in unfinished and self.resolver is None)
                or (unfinished.intersection(("collect", "read_images")) and self.brew is None)
                or ("summarize" in unfinished and rec["requires_summary"] and self.summarizer is no_summary)):
            return ("BREW_NOT_CONFIGURED", "没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN），不能继续处理")
        return None

    def resume_unfinished(self) -> None:
        """服务启动时接着跑上次没跑完（且没失败）的录音。"""
        for rec in self.store.all():
            st = rec["steps"]
            if "failed" not in st.values() and st.get("summarize") != "done" and not self.missing_node(rec):
                self.start(rec["id"])

    async def shutdown(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def wait(self, rec_id: str) -> None:
        task = self._tasks.get(rec_id)
        if task is not None:
            await task

    async def _run(self, rec_id: str) -> None:
        # 先解析：之后才知道有哪些步骤。两条分支同时跑（录音、视频只有 BeeBox 那条，图文笔记只有 Brew 那条），
        # 都成功了才摘要
        if not await self._run_steps(rec_id, [("resolve", self._resolve)]):
            return
        # 解析后才知道是否还需要语音节点。
        if self.missing_node(self.store.get(rec_id)):
            return
        try:
            branches = await asyncio.gather(
                self._run_steps(rec_id, [("collect", self._collect), ("read_images", self._read_images)]),
                self._run_steps(rec_id, [("queue", self._queue), ("transcribe", self._transcribe)]),
            )
        finally:
            self._refreshed.discard(rec_id)
        if all(branches):
            await self._run_steps(rec_id, [("summarize", self._summarize)])

    async def _run_steps(self, rec_id: str, actions: list) -> bool:
        """依次跑一条分支里还没做完的步骤；成功（或没有要做的）返回 True，有一步失败返回 False。

        first：本分支第一个真正要跑的步骤为 True（BeeBox 分支要先确认远端任务，见 _job_id）。
        """
        step, first = actions[0][0], True
        try:
            for step, action in actions:
                # 每步都重新读：「解析」之后才补上后面的步骤；没有的步骤（录音没有「解析」）跳过
                status = self.store.get(rec_id)["steps"].get(step)
                if status is None or status == "done":
                    continue
                self.store.set_step(rec_id, step, "running")
                await action(rec_id, first)
                self.store.set_step(rec_id, step, "done")
                first = False
            return True
        except (StepFailed, BeeBoxError, BrewError) as e:
            self.store.set_step(rec_id, step, "failed", error_code=e.code, error=e.message,
                                retryable=int(e.retryable))
        except asyncio.CancelledError:
            raise  # 服务停止：步骤保持 running，下次启动续跑
        except Exception as e:  # noqa: BLE001
            log.exception("录音 %s 在 %s 一步出错", rec_id, step)
            self.store.set_step(rec_id, step, "failed", error_code="INTERNAL_ERROR", error=str(e), retryable=1)
        return False

    async def _check_ready(self) -> None:
        body = await self.beebox.check_ready()
        try:
            await self.on_health(body)
        except Exception:  # noqa: BLE001 - 登录提醒出错不影响转写
            log.exception("处理 B 站登录状态时出错")

    async def _ensure_remote_job(self, rec_id: str) -> str:
        """保证 BeeBox 上有一个在跑（或已完成）的任务；能续就续，不重新上传。"""
        rec = self.store.get(rec_id)
        job_id = rec["asr_task_id"]
        if job_id:
            try:
                job = await self.beebox.get_job(job_id)
            except JobGone:
                # 查无记录不能证明节点副本均已删除。换号前留存原编号，不补发 DELETE。
                self.store.reserve_cleanup("beebox", job_id, "unconfirmed")
                job = None
            if job and job["status"] not in TERMINAL_FAILURES:
                return job_id
            if job and job["status"] == FAILED and job.get("retryable"):
                await self._check_ready()
                await self.beebox.retry(job_id)
                return job_id
            if job:
                # 不可重试的失败或已取消：这个任务没用了，删掉再新建（删不掉就留给 BeeBox 的保留期清理）
                await self._drop_job(job_id)
        return await self._submit(rec)

    async def _submit(self, rec: dict) -> str:
        """新建一个 BeeBox 任务：解析过的链接交直链，其他链接交原链接，录音上传文件。"""
        await self._check_ready()
        if rec["resolved"]:
            r = json.loads(rec["resolved"])
            job_id = await self.beebox.submit_direct(
                r["video_url"], title=r.get("title"), author=r.get("author"), platform=r.get("platform"),
                page_url=r.get("canonical_url") or rec["source_url"])
        elif rec["source_url"]:
            job_id = await self.beebox.submit_url(rec["source_url"], prefer=rec["prefer"])
        else:
            audio = Path(rec["original_path"])
            if not audio.is_file() and self.fetch_audio is not None:
                audio = await self.fetch_audio(rec)
            job_id = await self.beebox.submit_file(audio, rec["filename"])
        self.store.update(rec["id"], asr_task_id=job_id, asr_status=QUEUED, asr_stage=QUEUED, progress=0.0)
        return job_id

    async def _call_resolver(self, url: str) -> dict:
        if self.resolver is None:
            raise StepFailed("BREW_NOT_CONFIGURED",
                             "没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN），不能解析这个链接")
        try:
            result = await self.resolver(url)
        except BrewError as e:
            raise StepFailed(e.code, e.message, retryable=e.retryable) from e
        if not isinstance(result, dict):
            raise StepFailed("BREW_BAD_RESULT", "Brew 返回的解析结果格式看不懂（接口可能改了）")
        if isinstance(result.get("video_url"), str):
            result["video_url"] = result["video_url"].strip()
        return result

    async def _resolve(self, rec_id: str, first: bool) -> None:
        """解析一步：按 kind 补上后面的步骤。"""
        rec = self.store.get(rec_id)
        result = await self._call_resolver(rec["source_url"])
        kind, video_url = result.get("kind"), result.get("video_url")
        display = display_of(result)
        resolved = {k: result.get(k) for k in ("platform", "kind", "canonical_url", "video_url")} | {
            "title": display.get("title"), "author": display.get("author")}
        if kind in ("video", "mixed"):
            resolved["work_id"] = links.resolved_work_id(rec["source_url"], result)
        # 先把标题、作者记下来：列表里马上能显示标题（转写完会换成 BeeBox 结果里的 source）
        source = display | {k: v for k, v in (("platform", result.get("platform")),
                                              ("page_url", result.get("canonical_url"))) if isinstance(v, str) and v}
        fields = {"resolved": json.dumps(resolved, ensure_ascii=False),
                  "source_info": json.dumps(source, ensure_ascii=False)}
        has_video = isinstance(video_url, str) and bool(video_url)
        if kind in GRAPHIC_KINDS:
            # 公众号、X 的解析结果带配图列表：明确没有配图就不读图（小红书没有这个字段，照旧读图）
            no_images = isinstance(result.get("images"), list) and not result["images"]
            self.store.add_steps(rec_id, TEXT_STEPS if no_images else IMAGE_STEPS, **fields)
            return
        if kind in ("video", "mixed") and has_video:
            self.store.add_steps(rec_id, VIDEO_STEPS if kind == "video" else MIXED_STEPS, **fields)
            return
        self.store.update(rec_id, **fields)
        if kind in ("video", "mixed"):
            raise StepFailed("BREW_BAD_RESULT", "Brew 说这条笔记有视频，但没有给视频地址")
        raise StepFailed("BREW_BAD_RESULT", f"Brew 返回的笔记类型看不懂：{kind!r}")

    async def _refresh_direct(self, rec_id: str, job_id: str) -> str:
        """直链下载失败：让 Brew 重新解析一次，删掉旧任务，用新的 video_url 再提交一次。"""
        rec = self.store.get(rec_id)
        log.info("录音 %s 的视频直链下载失败，重新解析一次", rec_id)
        result = await self._call_resolver(rec["source_url"])
        video_url = result.get("video_url")
        if not isinstance(video_url, str) or not video_url:
            raise StepFailed("BREW_BAD_RESULT", "重新解析后 Brew 没有给视频地址")
        resolved = json.loads(rec["resolved"])
        identity = links.resolved_work_id(rec["source_url"], resolved)
        if (not identity or resolved.get("work_id", identity) != identity
                or links.resolved_work_id(rec["source_url"], result) != identity
                or resolved["kind"] != result.get("kind")):
            raise StepFailed("SOURCE_MISMATCH", "重新解析的结果与原作品不符，已暂停转写", retryable=False)
        resolved.update(display_of(result), work_id=identity, canonical_url=result["canonical_url"], video_url=video_url)
        self.store.update(rec_id, resolved=json.dumps(resolved, ensure_ascii=False))
        await self._drop_job(job_id)
        return await self._submit(self.store.get(rec_id))

    def _need_brew(self) -> BrewClient:
        if self.brew is None:
            raise StepFailed("BREW_NOT_CONFIGURED",
                             "没有配置 Brew（HOME_BREW_BASE_URL / HOME_BREW_TOKEN），不能抓取图文")
        return self.brew

    async def _collect(self, rec_id: str, first: bool) -> None:
        """抓取一步：Brew collect 拿正文、元数据和原图。任务做完不删，入库后才删。

        上次的任务还在跑（服务重启）就接着等；失败、取消或已经没了，就删掉重新提交。
        """
        brew = self._need_brew()
        rec = self.store.get(rec_id)
        job_id = rec["brew_job_id"]
        if job_id:
            try:
                job = await brew.get_job(job_id)
            except BrewError as e:
                if e.code != "JOB_NOT_FOUND":
                    raise
                job = None
            if job is None or job.get("status") in TERMINAL_FAILURES:
                await self._drop_brew_job(job_id)
                job_id = None
        if not job_id:
            resolved = json.loads(rec["resolved"] or "{}")
            url = resolved.get("canonical_url") or rec["source_url"]
            if resolved.get("platform") == "wechat":
                # 公众号用原链接：Brew 拼的 canonical_url 里 sn 可能取错（截成别的数字），拿它抓取会被当成已删除
                url = rec["source_url"]
            job_id = (await brew.submit({"kind": "collect", "url": url}))["id"]
            self.store.update(rec_id, brew_job_id=job_id, collected=None, image_text=None)
        await brew.wait(job_id)
        result = await brew.result(job_id)
        if not isinstance(result, dict) or not isinstance(result.get("files", []), list):
            raise StepFailed("BREW_BAD_RESULT", "Brew 返回的抓取结果格式看不懂（接口可能改了）")
        # 标题、作者以抓取结果为准（混合笔记转写完会换成 BeeBox 结果里的 source，标题作者是同一份）
        source = json.loads(rec["source_info"] or "{}") | display_of(result)
        self.store.update(rec_id, collected=json.dumps(result, ensure_ascii=False),
                          source_info=json.dumps(source, ensure_ascii=False))

    async def _read_images(self, rec_id: str, first: bool) -> None:
        """读图一步：Brew read_images 读出图上的文字。没有图片（只有实况视频、配图都没抓到）就跳过。"""
        brew = self._need_brew()
        rec = self.store.get(rec_id)
        collected = json.loads(rec["collected"] or "{}")
        if not image_files(collected):
            self.store.update(rec_id, image_text="")
            return
        try:
            result = await brew.run({"kind": "read_images", "source_job_id": rec["brew_job_id"]})
        except BrewError as e:
            if e.code in COLLECT_GONE:
                # 抓到的图在 Brew 上没了：抓取一步改回待做，重试时先重新抓取
                if rec["brew_job_id"]:
                    self.store.reserve_cleanup("brew", rec["brew_job_id"], "unconfirmed")
                self.store.set_step(rec_id, "collect", "pending", brew_job_id=None, collected=None)
                raise StepFailed(e.code, "Brew 上抓到的图片已经没了，重试时会重新抓取", retryable=True) from e
            raise
        material = result.get("material") if isinstance(result, dict) else None
        if not isinstance(material, str):
            raise StepFailed("BREW_BAD_RESULT", "Brew 返回的读图结果格式看不懂（接口可能改了）")
        if result.get("source_job_id") != rec["brew_job_id"]:
            raise StepFailed("SOURCE_MISMATCH", "Brew 读图结果对应另一条抓取任务", retryable=False)
        self.store.update(rec_id, image_text=material)

    async def _drop_brew_job(self, job_id: str) -> None:
        try:
            await self.brew.delete_job(job_id)
        except BrewError as e:
            log.warning("删除 Brew 任务 %s 失败：%s", job_id, e.message)

    def _job_failure(self, rec: dict, job: dict) -> StepFailed:
        code = job.get("error_code") or "TASK_FAILED"
        return StepFailed(code, hint(code, job.get("error")), retryable=bool(job.get("retryable")))

    async def _drop_job(self, job_id: str) -> None:
        try:
            await self.beebox.delete_job(job_id)
        except BeeBoxError as e:
            log.warning("删除 BeeBox 任务 %s 失败：%s", job_id, e.message)

    async def _follow(self, rec_id: str, job_id: str, wait_while: Callable[[str], bool]) -> dict:
        while True:
            job = await self.beebox.get_job(job_id)
            if job.get("id") != job_id:
                raise StepFailed("SOURCE_MISMATCH", "BeeBox 返回的任务编号不符", retryable=False)
            status = job["status"]
            self.store.update(rec_id, asr_status=status, asr_stage=job.get("stage"),
                              progress=round(float(job.get("progress") or 0.0) * 100, 1))
            if status == FAILED:
                rec = self.store.get(rec_id)
                if (rec_id not in self._refreshed and rec["resolved"]
                        and job.get("error_code") in DIRECT_DOWNLOAD_FAILURES):
                    self._refreshed.add(rec_id)
                    job_id = await self._refresh_direct(rec_id, job_id)
                    continue
                raise self._job_failure(rec, job)
            if status == CANCELLED:
                raise StepFailed("TASK_CANCELLED", hint("TASK_CANCELLED"), retryable=True)
            if not wait_while(status):
                return job
            await asyncio.sleep(self.poll_interval)

    async def _job_id(self, rec_id: str, first: bool) -> str:
        # 本轮第一步（新录音、重启续跑、用户重试）要确认远端任务；之后的步骤沿用同一个任务
        if first:
            return await self._ensure_remote_job(rec_id)
        return self.store.get(rec_id)["asr_task_id"]

    async def _queue(self, rec_id: str, first: bool) -> None:
        job_id = await self._job_id(rec_id, first)
        await self._follow(rec_id, job_id, lambda s: s == QUEUED)

    async def _transcribe(self, rec_id: str, first: bool) -> None:
        job_id = await self._job_id(rec_id, first)
        # 直链过期重新提交后任务换了：以 _follow 返回的为准
        job_id = (await self._follow(rec_id, job_id, lambda s: s != SUCCEEDED))["id"]
        result = await self.beebox.result(job_id)
        if result.get("job_id") != job_id or self.store.get(rec_id)["asr_task_id"] != job_id:
            raise StepFailed("SOURCE_MISMATCH", "BeeBox 转写结果的任务编号不符", retryable=False)
        md = await self.beebox.export(job_id, "md")
        srt = await self.beebox.export(job_id, "srt")
        source = result.get("source") or {}
        fields = {"asr_result_id": result.get("job_id"),
                  "transcript_md": md, "transcript_srt": srt, "source_info": json.dumps(source, ensure_ascii=False),
                  "progress": 100.0}
        # 混合笔记的另一条分支可能已经失败：别把它的错误清掉
        if "failed" not in self.store.get(rec_id)["steps"].values():
            fields |= {"error_code": None, "error": None, "retryable": None}
        self.store.update(rec_id, **fields)

    async def _summarize(self, rec_id: str, first: bool) -> None:
        rec = self.store.get(rec_id)
        if not rec["requires_summary"]:
            return  # 受理时只做转写，后加的 Brew 不自动接收旧文字稿
        fields = await self.summarizer(rec)
        if fields:
            self.store.update(rec_id, **fields)
