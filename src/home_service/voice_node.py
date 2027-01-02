"""独立托管入口只认固定的 BeeBox 业务实例。"""

import re
from dataclasses import dataclass
from typing import Literal

import httpx

from . import registry
from .registry import Unverified, check_read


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
    job: dict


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
    return JobState(status, status == "failed" and job["retryable"], job)


def check_transcript(result):
    if not isinstance(result["text"], str) or not result["text"].strip():
        raise Unverified


def check_export(response, fmt):
    """只确认导出能读、不是空的。Markdown 第一行是标题，不算内容。"""
    if response.status_code != 200:
        raise Unverified
    text = response.content.decode("utf-8")
    if not (text.partition("\n")[2] if fmt == "md" else text).strip():
        raise Unverified


async def find_job(client, known, matches):
    """提交途中断线后，在节点最近的任务里找出已受理、home 还没登记的那一个。"""
    response = check_read(await client.get("/v1/jobs"))
    if response.status_code != 200:
        return None
    return next((checked_id(job["id"]) for job in response.json()["items"]
                 if job["id"] not in known and matches(job)), None)


def known_jobs(inbox):
    with inbox.store.transaction(write=False) as db:
        return {row[0] for row in db.execute("""SELECT job_id FROM home_jobs WHERE job_id IS NOT NULL
            UNION SELECT job_id FROM home_link_video WHERE job_id IS NOT NULL
            UNION SELECT job_id FROM home_transcription_attempts WHERE job_id IS NOT NULL""")}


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
            check_export(response, fmt)
        except (httpx.HTTPError, UnicodeDecodeError, Unverified):
            if fmt == "srt":
                continue
            raise
        files[role] = response.content
    return files
