"""独立托管入口只认固定的 BeeBox 业务实例。"""

import re
from dataclasses import dataclass
from typing import Literal

import httpx

from . import registry
from .registry import TemporaryRead, Unverified, check_read


async def inspect_node(client, instance, *, require_ready=True):
    if require_ready:
        health = body(check_read(await client.get("/v1/health")))
        if (health["online"] is not True or health["ready"] is not True
                or health["queue"]["paused"] is not False):
            raise Unverified
    # BeeBox 对来源豁免的业务请求和持受限令牌的请求使用不同拒绝响应。
    async with client.stream("GET", "/v1/models") as denied:
        check_read(denied)
        scoped = "authorization" in client.headers
        if denied.status_code != (403 if scoped else 401):
            raise Unverified
        await denied.aread()
        error = denied.json()
        if (error["error_code"] != ("AUTH_ADMIN_REQUIRED" if scoped else "AUTH_REQUIRED")
                or (not scoped and error["stage"] != "auth")):
            raise Unverified
    response = check_read(await client.get("/v1/capabilities"))
    if response.status_code != 200 or (manifest := response.json())["instance_id"] != instance:
        raise Unverified
    return registry.parse(manifest, "beebox", instance)


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,128}", value):
        raise Unverified
    return value


def body(response, status=200):
    if response.status_code != status or not isinstance(data := response.json(), dict):
        raise Unverified
    return data


async def upload(client, stream, row):
    name = "audio." + row["format"]
    # 节点收完整份文件后还要落盘和核对摘要，按大小放宽等待回执的时间。
    timeout = httpx.Timeout(15, write=300, read=60 + row["size"] / (20 * 1024**2))
    metadata = body(await client.post("/v1/files", files={"file": (name, stream)}, timeout=timeout), 201)
    if metadata["size_bytes"] != row["size"] or metadata["sha256"] != row["sha256"]:
        raise Unverified
    return checked_id(metadata["id"])


def check_source(job, file_ref):
    if job["source"]["type"] != "file" or job["source"]["file_id"] != file_ref:
        raise Unverified


async def create(client, file_ref):
    source = {"type": "file", "file_id": file_ref}
    job = body(await client.post("/v1/jobs", json={"kind": "transcription", "source": source}), 201)
    check_source(job, file_ref)
    if job["kind"] != "transcription":
        raise Unverified
    return checked_id(job["id"])


@dataclass(frozen=True)
class JobState:
    status: Literal["running", "failed", "cancelled", "succeeded"]
    retryable: bool


async def read_job(client, row, *, retry=False) -> JobState:
    job_id = checked_id(row["job_id"])
    url = f"/v1/jobs/{job_id}"
    job = body(await client.post(url + "/retry") if retry else check_read(await client.get(url)))
    check_source(job, row["file_ref"])
    if job["id"] != job_id or job["kind"] != "transcription":
        raise Unverified
    status = job["status"]
    if status == "queued":
        status = "running"
    if status not in ("running", "failed", "cancelled", "succeeded") or type(job["retryable"]) is not bool:
        raise Unverified
    return JobState(status, status == "failed" and job["retryable"])


def check_transcript(result):
    # BeeBox 会另行规整任务全文的分段和标点空白。导出与段落仍须逐字一致。
    text = result["text"]
    if not isinstance(text, str) or not text.strip():
        raise Unverified
    expected = "".join(text.split())
    for parts in (result["paragraphs"], result["segments"]):
        if not isinstance(parts, list) or not parts:
            raise Unverified
        if any(not isinstance(p, dict) or not isinstance(p.get("text"), str) or not p["text"].strip()
               for p in parts):
            raise Unverified
        if "".join(word for p in parts for word in p["text"].split()) != expected:
            raise Unverified


def stamp(seconds, *, milliseconds=False):
    # BeeBox v1 先四舍五入到毫秒，Markdown 再取整秒。
    if type(seconds) not in (int, float) or seconds < 0:
        raise Unverified
    try:
        total, fraction = divmod(round(seconds * 1000), 1000)
    except (ValueError, OverflowError):
        raise Unverified
    minutes, seconds = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    clock = f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{clock},{fraction:03}" if milliseconds else clock


def speaker_name(part):
    speaker = part.get("speaker")
    if speaker is None:
        return ""
    if not isinstance(speaker, str):
        raise Unverified
    return f"说话人 {speaker}" if re.fullmatch("[0-9]+", speaker) else speaker


def markdown_section(paragraph):
    heading = f"## `{stamp(paragraph.get('start'))}`"
    if name := speaker_name(paragraph):
        heading += f" {name}"
    return f"{heading}\n\n{paragraph['text']}"


def subtitle(index, segment):
    start = stamp(segment.get("start"), milliseconds=True)
    end = stamp(segment.get("end"), milliseconds=True)
    name = speaker_name(segment)
    prefix = f"{name}: " if name else ""
    text = segment["text"].replace("\r\n", "\n").replace("\r", "\n")
    return f"{index}\n{start} --> {end}\n{prefix}{text}"


def check_export(response, fmt, result):
    # BeeBox v1 的标题取自文件名，不能证明导出的正文属于这次任务。
    media_type = {"md": "text/markdown", "srt": "application/x-subrip"}[fmt]
    headers = response.headers.get_list("content-type")
    if (response.status_code != 200 or len(headers) != 1
            or headers[0].partition(";")[0].strip().lower() != media_type
            or (response.charset_encoding or "utf-8").lower() != "utf-8"):
        raise Unverified
    content = response.content.decode("utf-8").replace("\r\n", "\n").removesuffix("\n")
    if fmt == "md":
        title, _, content = content.partition("\n\n")
        if not re.fullmatch(r"# \S[^\r\n]*", title):
            raise Unverified
        expected = "\n\n".join(markdown_section(p) for p in result["paragraphs"])
    else:
        expected = "\n\n".join(subtitle(i, s) for i, s in enumerate(result["segments"], 1))
    if content != expected.rstrip("\n"):
        raise Unverified


async def export(client, row, still_active):
    still_active()
    job_id = checked_id(row["job_id"])
    result = body(check_read(await client.get(f"/v1/jobs/{job_id}/result")))
    check_source(result, row["file_ref"])
    if result["job_id"] != job_id or result["status"] != "succeeded":
        raise Unverified
    check_transcript(result)
    files = {}
    for fmt, role in [("md", "transcript.md"), ("srt", "subtitles.srt")]:
        if fmt == "srt" and not row["subtitles"]:
            continue
        still_active()
        try:
            response = check_read(await client.get(f"/v1/jobs/{job_id}/exports/{fmt}"))
            check_export(response, fmt, result)
        except (httpx.HTTPError, UnicodeDecodeError, Unverified):
            if fmt == "srt":
                continue
            raise
        files[role] = response.content
    return files
