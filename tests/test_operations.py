"""独立内置模块的接口合约。合成模块从本地字节发布，绝不投递业务。"""

import asyncio

import pytest

from home_service import operations
from home_service.inbox_files import Rejected
from .conftest import bearer
from .test_catalog import CATALOG, admin, beer, change, identities, managed
from .test_inbox import confirm, submit, upload
from .test_minutes import OPS, brew
from .test_managed_transcription import voice


class Snapshot:
    VERSION = 1
    CAPABILITIES = ("content.collect",)
    PRIMARY = "article.md"

    @staticmethod
    def migrate(db):
        pass

    @staticmethod
    def offer(caps):
        return dict(title="资料", input={"kind": "test"}, options=[], required_outputs=["article.md"],
                    optional_outputs=[], data_use=[{"material": "link.url", "destination": "已批准站点"}])

    @staticmethod
    def validate(input, options, offer):
        if input != {"kind": "test"} or options:
            raise Rejected(400, "INVALID_REQUEST")

    @staticmethod
    def accept(db, inbox, row):
        assert operations.authorized(db, inbox, row)
        inbox.deliveries.publish(db, row, {"article.md": b"body", "image-0001.jpg": b"image"},
                                 {"article.md": "text/markdown", "image-0001.jpg": "image/jpeg"},
                                 {"kind": "test"}, ["ocr.txt"])

    @staticmethod
    def progress(db, row):
        return {"status": "succeeded"}

    @staticmethod
    def control(db, inbox, row, retry):
        raise Rejected(409, "ALREADY_COMPLETED")

    @staticmethod
    async def serve(inbox):
        await asyncio.Event().wait()


@pytest.mark.parametrize("incomplete", [False, True])
def test_registered_inline_operation_without_voice_or_upload(monkeypatch, brew, admin, beer, incomplete):
    if incomplete:
        original = Snapshot.offer
        monkeypatch.setattr(Snapshot, "offer", lambda caps: dict(original(caps), required_outputs=["article.md", "more.md"]))
    monkeypatch.setitem(operations.BUILTINS, "test.inline", Snapshot)
    with managed() as client:
        change(client, admin, "add", 0, node="brew")
        change(client, admin, "test", 1, node="brew")
        change(client, admin, "approve", 2, node="brew", capabilities=["content.collect"])
        view = client.get(OPS, headers=bearer(admin)).json()
        offer = next(op for op in view["operations"] if op["operation"] == "test.inline")
        body = dict(revision=0, operation="test.inline", app="beer", target="work", offer_digest=offer["offer_digest"])
        assert client.post(OPS + "/grant", headers=bearer(admin), json=body).status_code == 200
        [op] = client.get(CATALOG, headers=beer).json()["operations"]
        intent = dict(operation=op["id"], major=1, offer_revision=op["offer_revision"],
                      delivery_target="work", input={"kind": "test"}, options={})
        invalid = dict(intent, options={"f": "x"})
        assert client.post("/v1/plans", headers=beer, json=invalid).status_code == 400
        plan = client.post("/v1/plans", headers=beer, json=intent).json()
        body = dict(intent, plan_id=plan["plan_id"], request_id="one")
        assert submit(client, beer, body).status_code == 403
        assert confirm(client, beer, plan).status_code == 200
        assert upload(client, beer, plan).status_code == 400
        if incomplete:
            assert submit(client, beer, body).status_code == 409
            assert client.get("/v1/deliveries", headers=beer).json()["deliveries"] == []
            return
        run = submit(client, beer, body).json()
        assert run["status"] == "succeeded"
        assert submit(client, beer, body, options={"f": 1}).status_code == 409
        assert submit(client, beer, body).json() == run
        assert client.post(run["status_url"] + "/cancel", headers=beer).status_code == 409
        result = client.get(run["status_url"] + "/result", headers=beer).json()
        assert result["missing"] == ["ocr.txt"]
        img = next(a for a in result["artifacts"] if a["role"] == "image-0001.jpg")
        assert img["media_type"] == "image/jpeg"
        assert client.get("/v1/artifacts/" + img["id"] + "/content", headers=beer).content == b"image"
        assert not brew["writes"]
