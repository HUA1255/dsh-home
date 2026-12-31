"""在 home 主机本地初始化或轮换管理凭据，不提供 HTTP 自助授权。"""

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .identity import IdentityStore


def initialize(path: Path):
    """仅本机显式 init 可建库或升级已识别的旧库。"""
    if not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    else:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='home_identity'").fetchone():
                return IdentityStore(path)
            columns = {row[1] for row in db.execute("PRAGMA table_info(recordings)")}
            if not {"id", "filename", "original_path", "steps", "created_at"} <= columns:
                raise ValueError("无法识别为 home 数据库")
    return IdentityStore(path, migrate=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "rotate"])
    parser.add_argument("database", type=Path, help="home 的 SQLite 文件，init 可在已有私人目录下新建")
    args = parser.parse_args(argv)
    if not sys.stdout.isatty():
        parser.error("请在私人终端执行，禁止重定向管理凭据")
    try:
        store = initialize(args.database) if args.action == "init" else IdentityStore(args.database)
        token = store.local_admin(rotate=args.action == "rotate")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print("请立即保存到管理员的安全存储，仅此一次显示。", file=sys.stderr)
    print(token)


if __name__ == "__main__":
    main()
