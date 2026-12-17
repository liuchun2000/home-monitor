#!/usr/bin/env python3
"""把线上规则统一同步到 rule_specs.py 的最新定义（新增/修改/删除）。

规则的初始化信息（各事件的 prompt、VLM 契约、预置参数）唯一事实来源是
``camwatch/rule_specs.py``。本脚本读取该定义，与线上 DB 中的规则对比，输出
增删改计划并（在显式确认后）执行，让线上规则集合与定义保持一致。

用法（在 app/ 目录下）：
    # 1) 先看计划（默认 dry-run，不写库、不删任何东西）
    .venv/bin/python scripts/sync_rules.py

    # 2) 确认后执行同步：新增缺失规则 + 更新已有规则的 prompt/schema
    .venv/bin/python scripts/sync_rules.py --apply

    # 3) 连定义里已删除的规则一起删掉（需 --apply 同时给出）
    .venv/bin/python scripts/sync_rules.py --apply --delete

    # 4) 全字段覆盖（把线上规则重置为出厂定义，会丢掉你在界面调过的阈值/间隔；
    #    但 face_authoritative 等现场运行策略开关不覆盖）
    .venv/bin/python scripts/sync_rules.py --apply --full

策略（对应默认行为，均可在命令行覆盖）：
  - 同步范围：默认只同步 vlm_prompt / vlm_schema 两项；采样间隔、阈值、开关等
    运行参数保留线上现状，不覆盖你在界面调过的值。--full 才会全字段覆盖。
  - 删除：默认只"报告"线上存在但定义里已没有的规则；必须 --apply --delete 才真删。
  - 备份：任何写操作前先对 DB 做在线一致性备份（WAL 安全）。
  - 热更新：通过 REST API 写入，每个写操作都会触发 supervisor.sync()，无需重启服务。

其它：
    .venv/bin/python scripts/sync_rules.py --api http://127.0.0.1:9000   # 指定 API 地址
    .venv/bin/python scripts/sync_rules.py --token xxx                   # 指定 API token
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from camwatch.rule_specs import DEFAULT_VLM_SCHEMA, PRESET_RULES  # noqa: E402

# 只同步这两项（默认策略）：提示词 + VLM 输出契约。
SYNC_FIELDS = ("vlm_prompt", "vlm_schema")

# --full 也不覆盖的字段：属于现场运行策略开关，由用户在界面/摄像头 overrides
# 上决定，不该被"重置为出厂定义"悄悄改掉（现场 stranger.face_authoritative=1）。
FULL_SYNC_EXCLUDE = frozenset({"face_authoritative"})


# --------------------------------------------------------------------------- config
def load_env() -> dict[str, str]:
    """读取 app/.env 的 KEY=VALUE（不覆盖已存在的环境变量）。"""
    env: dict[str, str] = {}
    path = APP_DIR / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def default_api_base(env: dict[str, str]) -> str:
    host = os.getenv("CAMWATCH_HOST", env.get("CAMWATCH_HOST", "127.0.0.1"))
    port = os.getenv("CAMWATCH_PORT", env.get("CAMWATCH_PORT", "8080"))
    # 监听 0.0.0.0 时本机访问用 127.0.0.1
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{port}"


# --------------------------------------------------------------------------- http
class ApiClient:
    def __init__(self, base: str, token: str = ""):
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {e.code} {method} {path}: {detail}") from e


# --------------------------------------------------------------------------- backup
def backup_db() -> str:
    """在线一致性备份（服务在跑 + WAL 模式，不用直接拷文件）。"""
    env = load_env()
    # 实际配置键是 CAMWATCH_DB（见 Settings.db_path）；旧脚本误读 CAMWATCH_DB_PATH，
    # 导致改过 DB 路径时备份的是默认文件而不是服务真正在用的库。保留旧键兜底。
    raw = (
        os.getenv("CAMWATCH_DB")
        or env.get("CAMWATCH_DB")
        or env.get("CAMWATCH_DB_PATH")
        or "data/camwatch.db"
    )
    db_path = Path(raw)
    if not db_path.is_absolute():
        db_path = APP_DIR / db_path
    if not db_path.exists():
        raise RuntimeError(f"DB 不存在: {db_path}")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = db_path.with_name(f"{db_path.name}.bak-sync-{stamp}")
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(bak))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return str(bak)


# --------------------------------------------------------------------------- diff
def build_plan(online: list[dict[str, Any]], full: bool) -> dict[str, Any]:
    """对比线上与定义，产出 add/update/delete/unchanged 四类计划。"""
    by_id = {r.get("id"): r for r in online}
    adds, updates, deletes, unchanged = [], [], [], []
    valid_ids = set()

    for spec in PRESET_RULES:
        rid = spec["id"]
        valid_ids.add(rid)
        target = dict(spec)
        # schema 用全局默认（PRESET_RULES 未逐条写）
        target.setdefault("vlm_schema", DEFAULT_VLM_SCHEMA)
        if rid not in by_id:
            adds.append(target)
            continue
        cur = by_id[rid]
        fields = (
            [k for k in target if k not in FULL_SYNC_EXCLUDE]
            if full else [f for f in SYNC_FIELDS if f in target]
        )
        diff = {
            k: {"old": cur.get(k), "new": target[k]}
            for k in fields
            if cur.get(k) != target[k]
        }
        if diff:
            updates.append({"id": rid, "diff": diff, "payload": {k: v["new"] for k, v in diff.items()}})
        else:
            unchanged.append(rid)

    # 线上有、定义里没有：只报告，是否删除由 --delete 决定
    for r in online:
        if r.get("id") not in valid_ids:
            deletes.append({"id": r.get("id"), "name": r.get("name", "")})
    return {"add": adds, "update": updates, "delete": deletes, "unchanged": unchanged}


def _short(v: Any, n: int = 70) -> str:
    s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
    return s if len(s) <= n else s[:n] + "…"


def print_plan(plan: dict[str, Any], do_delete: bool) -> None:
    print("\n========== 同步计划 ==========")
    print(f"新增 {len(plan['add'])} · 修改 {len(plan['update'])} · "
          f"待删除 {len(plan['delete'])} · 无变化 {len(plan['unchanged'])}")

    for r in plan["add"]:
        print(f"  [新增] {r['id']} ({r.get('name', '')})")
    for u in plan["update"]:
        print(f"  [修改] {u['id']}")
        for k, d in u["diff"].items():
            print(f"      {k}: {_short(d['old'])}  ->  {_short(d['new'])}")
    if plan["delete"]:
        verb = "删除" if do_delete else "报告(未删,需 --delete)"
        for d in plan["delete"]:
            print(f"  [{verb}] {d['id']} ({d['name']})")
    if plan["unchanged"]:
        print("  [无变化] " + ", ".join(plan["unchanged"]))
    print("============================\n")


# --------------------------------------------------------------------------- apply
def apply_plan(api: ApiClient, plan: dict[str, Any], do_delete: bool) -> tuple[int, int, int]:
    added = updated = deleted = 0
    for spec in plan["add"]:
        api.call("POST", "/api/rules", spec)
        added += 1
    for u in plan["update"]:
        api.call("PUT", f"/api/rules/{u['id']}", u["payload"])
        updated += 1
    if do_delete:
        for d in plan["delete"]:
            api.call("DELETE", f"/api/rules/{d['id']}")
            deleted += 1
    return added, updated, deleted


# --------------------------------------------------------------------------- main
def main() -> int:
    env = load_env()
    ap = argparse.ArgumentParser(description="把线上规则同步到 rule_specs.py 最新定义")
    ap.add_argument("--api", default=default_api_base(env), help="API 基址，默认读 .env 的 host/port")
    ap.add_argument("--token", default=os.getenv("CAMWATCH_API_TOKEN", env.get("CAMWATCH_API_TOKEN", "")),
                    help="API token（若服务启用了鉴权）")
    ap.add_argument("--apply", action="store_true", help="真正执行；默认仅 dry-run 打印计划")
    ap.add_argument("--delete", action="store_true", help="删除线上存在但定义里已没有的规则（需配合 --apply）")
    ap.add_argument("--full", action="store_true", help="全字段覆盖（否则只同步 vlm_prompt/vlm_schema）")
    args = ap.parse_args()

    if args.delete and not args.apply:
        print("错误：--delete 需配合 --apply 使用（避免误删）。", file=sys.stderr)
        return 2

    api = ApiClient(args.api, args.token)
    try:
        online = api.call("GET", "/api/rules")
    except Exception as e:
        print(f"无法连接 API {args.api}: {e}", file=sys.stderr)
        print("请确认服务已启动，或用 --api 指定正确地址。", file=sys.stderr)
        return 1

    plan = build_plan(online, full=args.full)
    print_plan(plan, do_delete=args.delete)

    total = len(plan["add"]) + len(plan["update"]) + (len(plan["delete"]) if args.delete else 0)
    if not args.apply:
        print("[DRY-RUN] 未做任何修改。确认无误后加 --apply 执行。")
        return 0
    if total == 0:
        print("[APPLY] 无需变更，线上已是最新定义。")
        return 0

    bak = backup_db()
    print(f"[备份] {bak}")
    added, updated, deleted = apply_plan(api, plan, args.delete)
    print(f"[完成] 新增 {added} · 修改 {updated} · 删除 {deleted}（已触发管道热更新，无需重启）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
