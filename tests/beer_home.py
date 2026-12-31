"""供 Beer 端到端测试启动。stdin 关闭时停服并删除临时目录。"""
import asyncio
import hashlib
import json
import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import uvicorn

from home_service.app import create_app
from home_service.config import Settings
from . import fake_beebox, fake_brew, fake_mail

PAGE = fake_brew.NOTE_URL.split("?")[0]


def legacy_database(path):
    """先建不含 source_info、resolved 和请求表的旧库，交由真实 home 迁移、取回。"""
    steps = {"upload": "done", "queue": "done", "transcribe": "done", "summarize": "done", "store": "pending"}
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("""CREATE TABLE recordings (
            id TEXT PRIMARY KEY, filename TEXT, original_path TEXT, created_at TEXT, updated_at TEXT,
            steps TEXT, source_url TEXT, transcript_md TEXT, transcript_srt TEXT, summary TEXT)""")
        db.execute("""INSERT INTO recordings VALUES (
            'legacy', ?, '', '2026-11-01', '2026-11-01', ?, ?, '旧文字稿', '旧字幕', '旧摘要')""",
                   (PAGE, json.dumps(steps), PAGE))


class TraceNode(httpx.ASGITransport):
    """按 home 发出请求的顺序，记录两台模拟节点的业务步骤。"""

    def __init__(self, node, steps):
        super().__init__(app=node.app)
        self.steps = steps

    async def handle_async_request(self, request):
        if request.method == "POST":
            if request.url.path == "/v1/jobs":
                self.steps.append(json.loads(await request.aread())["kind"])
            elif request.url.path == "/v1/resolve":
                self.steps.append("resolve")
            elif request.url.path == "/v1/files":
                self.steps.append("upload")
        return await super().handle_async_request(request)


async def serve(root, kind):
    steps = []
    speech, brew, mail = fake_beebox.FakeBeeBox(), fake_brew.FakeBrew(), fake_mail.FakeMail()
    wrong_note = kind == "wrong-note"
    if wrong_note:
        kind = "mixed"
    brew.resolve_replies = [fake_brew.resolve_reply(kind, canonical_url=PAGE)]
    brew.collect_reply = fake_brew.collect_result(kind, canonical_url=PAGE)
    if wrong_note:
        brew.collect_reply.update(note_id="68a1b2c3d4e5f60718293a4c", canonical_url=PAGE[:-1] + "c")
    # fake_brew 默认给出固定长度和校验值。让节点清单匹配它实际提供的合成附件。
    for item in brew.collect_reply["files"]:
        data = fake_brew.file_bytes(item["filename"])
        item.update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())

    settings = Settings(
        access_key="fixture", db_path=root / "test.sqlite3", originals_dir=root / "originals",
        beebox_base_url="http://speech.test", beebox_token=fake_beebox.TOKEN,
        brew_base_url="http://brew.test", brew_token=fake_brew.TOKEN,
        notify_url=fake_mail.URL, notify_token=fake_mail.TOKEN,
        health_interval=0, poll_interval=0,
    )
    settings.originals_dir.mkdir()
    if kind == "legacy":
        legacy_database(settings.db_path)

    def snapshot():
        return dict(
            resolved=brew.resolved, jobs=steps,
            speech=len(speech.jobs), uploads=len(speech.files), brew=len(brew.jobs),
            attachments=sum(len(job["files"]) for job in brew.jobs.values()),
            originals=[p.name for p in settings.originals_dir.rglob("*") if p.is_file()],
            notices=len(mail.sent),
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        while True:
            app = create_app(settings, beebox_transport=TraceNode(speech, steps),
                             brew_transport=TraceNode(brew, steps), notify_transport=mail.transport)
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            task = asyncio.create_task(server.serve(sockets=[sock.dup()]))
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("home 未启动")
                await asyncio.sleep(0.01)
            print(json.dumps(f"http://127.0.0.1:{sock.getsockname()[1]}"), flush=True)
            while (command := (await asyncio.to_thread(sys.stdin.readline)).strip()) in ("state", "lose-image"):
                if command == "lose-image":
                    for job in brew.jobs.values():
                        job["files"] = [f for f in job["files"] if f["filename"] != "02.webp"]
                print(json.dumps(snapshot()), flush=True)
            server.should_exit = True
            await task
            if command != "restart":
                return


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(serve(Path(folder), sys.argv[1]))
