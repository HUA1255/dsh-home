"""在 home 主机本地初始化或轮换管理凭据，不提供 HTTP 自助授权。"""

import argparse
import sqlite3
import sys
from pathlib import Path

from .identity import IdentityStore


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "rotate"])
    parser.add_argument("database", type=Path, help="已启动过的 home 使用的 SQLite 文件")
    args = parser.parse_args(argv)
    if not sys.stdout.isatty():
        parser.error("请在私人终端执行，禁止重定向管理凭据")
    try:
        store = IdentityStore(args.database)
        token = store.local_admin(rotate=args.action == "rotate")
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print("请立即保存到管理员的安全存储，仅此一次显示。", file=sys.stderr)
    print(token)


if __name__ == "__main__":
    main()
