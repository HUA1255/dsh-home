"""独立摘要。材料由客户端以文件提交，不影响已交付的文字稿和正文。"""

import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import managed_job, registry
from .inbox_files import Rejected

VERSION = 1
PRIMARY = "summary.md"
CAPABILITIES = ("text.summarize",)
MAX_BYTES = 8 * 1024 * 1024
TYPES = ("会议", "口述灵感", "课程讲座", "视频", "图文")
SummaryType = Literal["会议", "口述灵感", "课程讲座", "视频", "图文"]


class Material(BaseModel, extra="forbid", strict=True):
    kind: Literal["transcript", "text", "ocr"]
    content: str = Field(min_length=1)

    @field_validator("content")
    @classmethod
    def readable(cls, value):
        if not value.strip() or "\0" in value:
            raise ValueError
        return value


class Background(BaseModel, extra="forbid", strict=True):
    title: str = Field(default="", max_length=500)
    author: str = Field(default="", max_length=500)


class Bundle(BaseModel, extra="forbid", strict=True):
    materials: Annotated[list[Material], Field(min_length=1, max_length=8)]
    background: Background = Background()


def offer(caps):
    return {"title": "生成摘要", "input": {"kind": "material.bundle", "max_bytes": MAX_BYTES},
            "options": [{"id": "type", "type": "choice", "values": list(TYPES), "default": None}],
            "required_outputs": [PRIMARY], "optional_outputs": [],
            "data_use": [{"material": "文字稿、正文、图片文字、标题和作者",
                          "destination": "OpenCode Go / " + caps["text.summarize"]["model"]}]}


def load(inbox, row):
    with inbox.files.open_checked(row) as stream:
        inbox.files.verify(row, stream)
        try:
            return Bundle.model_validate_json(stream.read())
        except ValidationError:
            raise Rejected(422, "INVALID_MATERIAL") from None


class SummaryJob(managed_job.NodeJob):
    operation = CAPABILITIES[0]
    capability = CAPABILITIES[0]
    node = "brew"
    kind = step = "summary"

    def request(self, inbox, row):
        bundle = load(inbox, row)
        # 节点不收空字段，录音通常没有作者。
        background = {key: value for key, value in bundle.background.model_dump().items() if value.strip()}
        return {"kind": "summary", "type": json.loads(row["payload"])["options"].get("type"),
                "materials": bundle.model_dump()["materials"], **({"background": background} if background else {})}

    async def collect(self, row, read, path):
        response = await read(path + "/result")
        body = response.json()
        result = body["result"]
        chosen = json.loads(row["payload"])["options"].get("type")
        text = result["markdown"]
        if (response.status_code != 200 or body["job_id"] != row["job_id"] or body["kind"] != "summary"
                or body["status"] != "succeeded" or result["type"] not in TYPES
                or (chosen and result["type"] != chosen) or not isinstance(text, str) or not text.strip()):
            raise registry.Unverified
        source = {"kind": "material.bundle", "file_id": row["file_id"], "type": result["type"]}
        return {PRIMARY: text.encode()}, {PRIMARY: "text/markdown"}, source, []


JOB = SummaryJob()
migrate, accept = managed_job.migrate, managed_job.accept
progress, control, serve = JOB.progress, JOB.control, JOB.serve
