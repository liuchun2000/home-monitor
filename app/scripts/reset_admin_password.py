#!/usr/bin/env python3
"""把管理员密码重置回默认的 admin/admin（并恢复「首次登录强制改密」）。

忘记密码或把自己锁在门外时的离线恢复脚本。直接操作 SQLite 数据库：
  - 若管理员账号不存在则创建；
  - 重置密码为默认值，重新置 must_change_password=1（下次登录必须改密）；
  - 清除登录失败计数与锁定；
  - 吊销该用户全部已有会话（已登录的浏览器/设备会被立刻踢下线）。

用法（在 app/ 目录下）：
    .venv/bin/python scripts/reset_admin_password.py
    .venv/bin/python scripts/reset_admin_password.py --db data/camwatch.db

说明：
  - 数据库路径默认取配置（CAMWATCH_DB，默认 data/camwatch.db）；相对路径按 app/ 目录解析。
  - 无需停止服务：写入的是同一个 SQLite 库，会话删除后立即生效。
  - 重置后请尽快在浏览器登录并修改默认密码。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from camwatch.auth import DEFAULT_PASSWORD, DEFAULT_USERNAME, hash_password  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402


def resolve_db_path(cli_db: str | None) -> Path:
    if cli_db:
        p = Path(cli_db).expanduser()
        return p if p.is_absolute() else (Path.cwd() / p).resolve()
    settings = Settings.load(APP_DIR / ".env")
    p = Path(settings.db_path).expanduser()
    return p if p.is_absolute() else (APP_DIR / p).resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把管理员密码重置回默认 admin/admin（首次登录强制改密）"
    )
    parser.add_argument(
        "--db",
        default=None,
        help="数据库路径，默认取 CAMWATCH_DB（相对路径按 app/ 目录解析）",
    )
    args = parser.parse_args(argv)

    db_path = resolve_db_path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在: {db_path}", file=sys.stderr)
        print("请检查 CAMWATCH_DB 或使用 --db 指定正确路径。", file=sys.stderr)
        return 1

    db = Database(str(db_path))
    try:
        user = db.get_user_by_username(DEFAULT_USERNAME)
        if user is None:
            db.create_user(
                DEFAULT_USERNAME,
                hash_password(DEFAULT_PASSWORD),
                must_change_password=True,
            )
            user = db.get_user_by_username(DEFAULT_USERNAME)
            action = "已创建管理员账号"
        else:
            db.reset_user_password(user.id, hash_password(DEFAULT_PASSWORD))
            action = "已重置管理员密码"
        if user is None:
            print("重置失败：无法读取管理员账号", file=sys.stderr)
            return 1
        db.delete_user_sessions(user.id)
    finally:
        db.close()

    print(f"数据库: {db_path}")
    print(f"{action}: {DEFAULT_USERNAME} / {DEFAULT_PASSWORD}")
    print("已清除登录失败锁定，并吊销该账号全部会话（需重新登录）。")
    print("下次登录会强制要求修改默认密码。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
