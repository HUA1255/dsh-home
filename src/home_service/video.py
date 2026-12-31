"""视频链接转写。只依赖语音节点，默认本地识别，可选优先使用平台字幕。"""

import json
import re
from urllib.parse import urlsplit

from . import links, managed_job, voice_node
from .inbox_files import Rejected
from .registry import Unverified

VERSION = 1
PRIMARY = "transcript.md"
NODES = ("beebox",)
CAPABILITIES = ("speech.transcribe",)
SITES = {p.key: p.name for p in links.PLATFORMS if p.route == links.BEEBOX}
SUBTITLES = ("platform_manual", "platform_auto")

# 节点错误码到稳定原因。未列出的按一般转写失败处理，不透传节点原文。
REASONS = {
    "VIDEO_NOT_ACCESSIBLE": "video_unavailable",
    "VIDEO_LOGIN_REQUIRED": "login_required",
    "VIDEO_SUBTITLE_UNAVAILABLE": "subtitles_unavailable",
    "VIDEO_PLATFORM_FAILED": "site_failed",
    "VIDEO_AUDIO_DOWNLOAD_FAILED": "download_failed",
    "DOWNLOAD_NETWORK_ERROR": "download_failed",
    "DOWNLOAD_TIMEOUT": "download_failed",
    "LOCAL_TOOL_MISSING": "node_tool_missing",
    "NO_AUDIO_STREAM": "no_audio",
    "FILE_TOO_LARGE": "file_too_large",
}


def offer(caps):
    cap = caps["speech.transcribe"]
    platforms = [key for key in SITES if key in cap.get("platforms", [])]
    if "media.link" not in cap["accepts"] or not platforms:
        return
    sites = "、".join(SITES[key] for key in platforms)
    return dict(title="视频转写", input={"kind": "link.url", "platforms": platforms},
                options=[{"id": "prefer_subtitles", "type": "boolean", "default": False}],
                required_outputs=["source.json", PRIMARY], optional_outputs=["subtitles.srt"],
                data_use=[{"material": "link.url", "destination": f"已批准站点（{sites}）"},
                          {"material": "media", "destination": "家庭语音服务（媒体下载与本地转写）"}])


def unavailable(caps, offer):
    """就绪状态随时波动，只用于提示和试算校验，不进入授权摘要。"""
    ready = caps["speech.transcribe"].get("link_readiness", {})
    result = []
    for key in offer["input"]["platforms"]:
        site = ready.get(key)
        if site and not site["asr"]:
            result.append({"platform": key, "reason": "subtitles_only" if site["subtitles"] else "site_unready"})
    return result


def platform(url):
    """拒绝用户信息、端口、分享文案和嵌套链接。"""
    site = links.match(url)
    if (not site or site.route != links.BEEBOX or not url.isascii() or not url.isprintable()
            or re.search(r"[ <>\\]", url) or url.count("://") != 1):
        return
    page = urlsplit(url)
    if page.netloc.lower() != page.hostname or not (page.path.strip("/") or page.query):
        return
    return site.key


def validate(input, options, offer):
    if (set(input) != {"kind", "url"} or input["kind"] != "link.url" or not isinstance(input["url"], str)
            or options.keys() - {"prefer_subtitles"} or type(options.get("prefer_subtitles", False)) is not bool):
        raise Rejected(400, "INVALID_REQUEST")
    site = platform(input["url"])
    if site not in offer["input"]["platforms"]:
        raise Rejected(400, "UNSUPPORTED_LINK")
    for item in offer["input"].get("unavailable", []):
        if item["platform"] == site and not (item["reason"] == "subtitles_only" and options.get("prefer_subtitles")):
            raise Rejected(409, "PLATFORM_UNAVAILABLE")


class VideoJob(managed_job.NodeJob):
    operation = "video.transcribe"
    capability = "speech.transcribe"
    node = "beebox"
    kind = step = "transcription"

    def request(self, inbox, row):
        payload = json.loads(row["payload"])
        body = {"kind": "transcription", "source": {"type": "url", "url": payload["input"]["url"]}}
        # 不传 prefer 时节点先找平台字幕，没有再本地识别。
        if not payload["options"].get("prefer_subtitles"):
            body["options"] = {"prefer": "asr"}
        return body

    def check(self, row, job):
        url = json.loads(row["payload"])["input"]["url"]
        source = job["source"]
        if source["type"] != "url" or source["url"] != url or source["platform"] != platform(url):
            raise Unverified

    async def adopt(self, inbox, row, client):
        request = self.request(inbox, row)

        def matches(job):
            prefer = (job.get("options") or {}).get("prefer")
            return (job["source"].get("url") == request["source"]["url"]
                    and prefer == request.get("options", {}).get("prefer"))

        return await voice_node.find_job(client, voice_node.known_jobs(inbox), matches)

    def failure(self, job):
        return REASONS.get(job.get("error_code"), "transcription_failed")

    def refusal(self, response):
        if response.status_code == 400 and response.json().get("error_code") in ("INVALID_URL", "UNSUPPORTED_URL"):
            return "link_rejected"

    def source(self, row, result):
        payload = json.loads(row["payload"])
        source = result["source"]
        text = source["text_source"]
        if text != "asr" and (text not in SUBTITLES or not payload["options"].get("prefer_subtitles")):
            raise Unverified
        duration = source.get("duration_ms")
        if duration is not None and (type(duration) is not int or duration < 0):
            raise Unverified
        part = source.get("part")
        if part is not None and (type(part) is not int or part < 1):
            raise Unverified
        words = {}
        for key in ("title", "author", "part_title"):
            value = source.get(key)
            if value is not None and not isinstance(value, str):
                raise Unverified
            words[key] = " ".join((value or "").split())[:500]
        return dict(kind="link.url", content_kind="video", url=source["url"], platform=source["platform"],
                    title=words["title"], author=words["author"], duration_ms=duration, text_source=text,
                    part=part, part_title=words["part_title"], verified=True)

    async def collect(self, row, read, path):
        result = voice_node.body(await read(path + "/result"))
        if result["job_id"] != row["job_id"] or result["status"] != "succeeded":
            raise Unverified
        self.check(row, result)
        source = self.source(row, result)
        if result["text"] == "" and result["segments"] == [] and result["paragraphs"] == []:
            return "no_speech"
        voice_node.check_transcript(result)
        markdown = await read(path + "/exports/md")
        voice_node.check_export(markdown, "md")
        files = {"source.json": json.dumps(source, ensure_ascii=False).encode(), PRIMARY: markdown.content}
        media = {"source.json": "application/json", PRIMARY: "text/markdown"}
        missing = []
        response = await read(path + "/exports/srt", optional=True)
        try:
            voice_node.check_export(response, "srt")
            files["subtitles.srt"], media["subtitles.srt"] = response.content, "application/x-subrip"
        except (UnicodeDecodeError, Unverified):
            missing.append("subtitles.srt")
        return files, media, source, missing


JOB = VideoJob()
migrate, accept = managed_job.migrate, managed_job.accept
progress, control, serve = JOB.progress, JOB.control, JOB.serve
