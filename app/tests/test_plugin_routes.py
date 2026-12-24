"""P1-3 插件路由与前端挂载点验收：camwatch.routes entry_points、固定前缀、隔离与鉴权。

覆盖：
  1. 示例插件（真装）暴露 /api/plugins 清单、/api/plugins/demo/ping 与 ui.js，并在 /api/health 可见；
  2. 伪造 entry_points 插件：router 挂到固定前缀 /api/plugins/<name>（含插件自带 prefix 叠加），UI 元数据正确；
  3. 契约不兼容的插件路由被跳过并记录错误；缺 router / 导入失败同样只记错不影响其它插件；
  4. 插件路由（含 /api/plugins 清单）受登录鉴权保护，未登录返回 401。

运行：
    cd app && .venv/bin/python -m pytest tests/test_plugin_routes.py -q
"""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

from camwatch.api import plugin_routes
from camwatch.api.deps import build_state, set_state
from camwatch.api.main import create_app
from camwatch.config import Settings


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _write_plugin(tmp: Path, pkg: str, source: str, *, dist: str, ep_value: str | None = None) -> None:
    """在 tmp 下生成插件模块与 dist-info（entry point 指向模块）。"""
    (tmp / f"{pkg}.py").write_text(source, encoding="utf-8")
    d = tmp / f"{dist}.dist-info"
    if not d.exists():
        d.mkdir()
    ep = d / "entry_points.txt"
    head = "[camwatch.routes]\n"
    if not ep.exists():
        ep.write_text(head, encoding="utf-8")
    with ep.open("a", encoding="utf-8") as fp:
        fp.write(f"routes.{pkg} = {ep_value or pkg}\n")


@pytest.fixture()
def fake_path(monkeypatch: pytest.MonkeyPatch):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-plugin-routes-"))
    monkeypatch.syspath_prepend(str(tmp))
    importlib.invalidate_caches()
    created: list[str] = []

    def _add(pkg: str, source: str, *, dist: str = "fake_camwatch_routes", ep_value: str | None = None) -> None:
        _write_plugin(tmp, pkg, source, dist=dist, ep_value=ep_value)
        created.append(pkg)

    yield _add, tmp
    plugin_routes.reset()
    for pkg in created:
        sys.modules.pop(pkg, None)
    shutil.rmtree(tmp, ignore_errors=True)


GOOD_PLUGIN = '''
from fastapi import APIRouter
camwatch_contract = "1.2"
UI = {"label": "Fake 面板", "hint": "假插件"}
router = APIRouter()

@router.get("/ping")
def ping():
    return {"ok": True, "from": "fake"}

@router.get("/ui.js")
def ui_js():
    return {"js": True}
'''

PREFIXED_PLUGIN = '''
from fastapi import APIRouter
router = APIRouter(prefix="/inner")

@router.get("/hello")
def hello():
    return {"ok": True}
'''

BAD_CONTRACT_PLUGIN = '''
from fastapi import APIRouter
camwatch_contract = "2.0"
router = APIRouter()

@router.get("/ping")
def ping():
    return {"ok": True}
'''

NO_ROUTER_PLUGIN = 'camwatch_contract = "1.2"\nVALUE = 1\n'


def test_demo_plugin_routes_and_ui() -> None:
    pytest.importorskip("camwatch_plugin_demo")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-routes-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        from fastapi.testclient import TestClient

        client = TestClient(create_app(s))
        rows = client.get("/api/plugins")
        assert rows.status_code == 200, rows.text
        plugins = {p["name"]: p for p in rows.json()}
        assert "demo" in plugins
        demo = plugins["demo"]
        assert demo["ui"] is True
        assert demo["ui_entry"] == "/api/plugins/demo/ui.js"
        assert demo["label"] == "示例面板"
        assert demo["contract"] == "1.2"

        r = client.get("/api/plugins/demo/ping")
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True and r.json()["plugin"] == "demo"

        r = client.get("/api/plugins/demo/ui.js")
        assert r.status_code == 200, r.text
        assert "javascript" in r.headers["content-type"]
        assert "export async function mount" in r.text

        health = client.get("/api/health").json()
        assert "plugins" in health and health["plugins"]["errors"] == {}
        names = [p["name"] for p in health["plugins"]["routes"]]
        assert "demo" in names
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_fake_routes_plugin_mounted_under_fixed_prefix(fake_path: Any) -> None:
    add, _tmp = fake_path
    pkg = "good_routes"
    add(pkg, GOOD_PLUGIN)
    router = plugin_routes.discover_plugin_routes()
    paths = {getattr(r, "path", "") for r in router.routes}
    assert f"/api/plugins/{pkg}/ping" in paths
    assert f"/api/plugins/{pkg}/ui.js" in paths
    snap = plugin_routes.snapshot()
    assert snap["errors"].get(pkg) is None
    meta = next(p for p in snap["routes"] if p["name"] == pkg)
    assert meta["label"] == "Fake 面板" and meta["ui"] is True
    assert meta["ui_entry"] == f"/api/plugins/{pkg}/ui.js"
    assert meta["contract"] == "1.2"


def test_plugin_router_prefix_is_stacked(fake_path: Any) -> None:
    add, _tmp = fake_path
    pkg = "prefixed_routes"
    add(pkg, PREFIXED_PLUGIN)
    router = plugin_routes.discover_plugin_routes()
    paths = {getattr(r, "path", "") for r in router.routes}
    assert f"/api/plugins/{pkg}/inner/hello" in paths
    meta = next(p for p in plugin_routes.snapshot()["routes"] if p["name"] == pkg)
    assert meta["ui"] is False and meta["ui_entry"] is None
    assert meta["contract"] is None, "未声明契约在 1.x 期间按兼容处理"


def test_incompatible_contract_route_skipped(fake_path: Any) -> None:
    add, _tmp = fake_path
    pkg = "bad_contract_routes"
    add(pkg, BAD_CONTRACT_PLUGIN)
    router = plugin_routes.discover_plugin_routes()
    assert not [r for r in router.routes if f"/api/plugins/{pkg}" in getattr(r, "path", "")]
    snap = plugin_routes.snapshot()
    assert pkg in snap["errors"]
    assert "主版本不兼容" in snap["errors"][pkg]
    assert all(p["name"] != pkg for p in snap["routes"])


def test_missing_router_and_import_error_isolated(fake_path: Any) -> None:
    add, tmp = fake_path
    good = "good_isolated_routes"
    no_router = "no_router_routes"
    add(good, GOOD_PLUGIN, dist="iso_dist")
    add(no_router, NO_ROUTER_PLUGIN, dist="iso_dist")
    # 指向不存在的模块：ep.load() 抛 ModuleNotFoundError，只记错不阻断其它插件
    ep_file = tmp / "iso_dist.dist-info" / "entry_points.txt"
    with ep_file.open("a", encoding="utf-8") as fp:
        fp.write("routes.missing_mod = missing_camwatch_routes_module_xyz\n")
    importlib.invalidate_caches()

    router = plugin_routes.discover_plugin_routes()
    paths = {getattr(r, "path", "") for r in router.routes}
    assert f"/api/plugins/{good}/ping" in paths, "坏插件不应影响好插件"
    snap = plugin_routes.snapshot()
    assert no_router in snap["errors"] and "router" in snap["errors"][no_router]
    assert "missing_mod" in snap["errors"]
    assert any(p["name"] == good for p in snap["routes"])


def test_invalid_plugin_name_rejected_with_explicit_error(fake_path: Any) -> None:
    add, tmp = fake_path
    pkg = "valid_named_routes"
    add(pkg, GOOD_PLUGIN, dist="name_check_dist")
    ep_file = tmp / "name_check_dist.dist-info" / "entry_points.txt"
    with ep_file.open("a", encoding="utf-8") as fp:
        fp.write("routes._bad = valid_named_routes\n")
    importlib.invalidate_caches()
    router = plugin_routes.discover_plugin_routes()
    snap = plugin_routes.snapshot()
    assert "routes._bad" in snap["errors"]
    assert "非法" in snap["errors"]["routes._bad"]
    paths = {getattr(r, "path", "") for r in router.routes}
    assert any(path.startswith(f"/api/plugins/{pkg}/") for path in paths), "非法入口不影响好插件"
    assert not any("/api/plugins/_bad" in path for path in paths)


def test_duplicate_plugin_names_all_rejected(fake_path: Any) -> None:
    _add_unused, tmp = fake_path
    (tmp / "dup_a_routes.py").write_text(GOOD_PLUGIN, encoding="utf-8")
    (tmp / "dup_b_routes.py").write_text(GOOD_PLUGIN, encoding="utf-8")
    for dist, mod in (("dup_dist_a", "dup_a_routes"), ("dup_dist_b", "dup_b_routes")):
        d = tmp / f"{dist}.dist-info"
        d.mkdir()
        (d / "entry_points.txt").write_text(
            f"[camwatch.routes]\nroutes.dup = {mod}\n", encoding="utf-8"
        )
    importlib.invalidate_caches()
    try:
        router = plugin_routes.discover_plugin_routes()
        snap = plugin_routes.snapshot()
        assert "dup" in snap["errors"]
        assert "同名冲突" in snap["errors"]["dup"]
        assert all(p["name"] != "dup" for p in snap["routes"])
        assert not any("/api/plugins/dup" in getattr(r, "path", "") for r in router.routes)
    finally:
        sys.modules.pop("dup_a_routes", None)
        sys.modules.pop("dup_b_routes", None)


def test_ui_declared_without_ui_route_rejected(fake_path: Any) -> None:
    add, _tmp = fake_path
    pkg = "ui_missing_routes"
    add(pkg, '''
from fastapi import APIRouter
UI = {"label": "无入口面板"}
router = APIRouter()

@router.get("/ping")
def ping():
    return {"ok": True}
''', dist="ui_missing_dist")
    router = plugin_routes.discover_plugin_routes()
    snap = plugin_routes.snapshot()
    assert pkg in snap["errors"]
    assert "ui.js" in snap["errors"][pkg]
    assert not any(f"/api/plugins/{pkg}" in getattr(r, "path", "") for r in router.routes)
    assert all(p["name"] != pkg for p in snap["routes"])


def test_ui_cannot_override_entry_and_route_paths_confined(fake_path: Any) -> None:
    add, _tmp = fake_path
    bad_ui = "ui_override_routes"
    add(bad_ui, '''
from fastapi import APIRouter
UI = {"label": "x", "entry": "/api/cameras"}
router = APIRouter()

@router.get("/ui.js")
def ui_js():
    return {}
''', dist="ui_bad_dist")
    bad_path = "escape_routes"
    add(bad_path, '''
from fastapi import APIRouter
router = APIRouter()

@router.get("/../cameras")
def escape():
    return {}
''', dist="escape_dist")
    dup_route = "dup_route_routes"
    add(dup_route, '''
from fastapi import APIRouter
router = APIRouter()

@router.get("/same")
def a():
    return {}

@router.get("/same")
def b():
    return {}
''', dist="dup_route_dist")
    router = plugin_routes.discover_plugin_routes()
    snap = plugin_routes.snapshot()
    assert "不支持的键" in snap["errors"][bad_ui]
    assert "越界" in snap["errors"][bad_path]
    assert "路由冲突" in snap["errors"][dup_route]
    paths = {getattr(r, "path", "") for r in router.routes}
    assert not any(bad_ui in p or bad_path in p or dup_route in p for p in paths)


def test_allowlist_filters_routes_entry_points(fake_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    add, _tmp = fake_path
    good = "allow_good_routes"
    blocked = "allow_blocked_routes"
    add(good, GOOD_PLUGIN)
    add(blocked, GOOD_PLUGIN)

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", f"routes.{good}")
    router = plugin_routes.discover_plugin_routes()
    paths = {getattr(r, "path", "") for r in router.routes}
    assert f"/api/plugins/{good}/ping" in paths
    assert not any(f"/api/plugins/{blocked}" in p for p in paths)
    snap = plugin_routes.snapshot()
    assert f"routes.{blocked}" in snap["errors"]
    assert "CAMWATCH_PLUGIN_ALLOWLIST" in snap["errors"][f"routes.{blocked}"]
    assert any(p["name"] == good for p in snap["routes"])
    assert all(p["name"] != blocked for p in snap["routes"])

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "routes.*")
    router = plugin_routes.discover_plugin_routes()
    paths = {getattr(r, "path", "") for r in router.routes}
    assert f"/api/plugins/{blocked}/ping" in paths
    assert plugin_routes.snapshot()["errors"].get(f"routes.{blocked}") is None


def test_probe_plugin_routes_reports_without_mounting(
    fake_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    add, _tmp = fake_path
    good = "probe_good_routes"
    bad = "probe_bad_routes"
    add(good, GOOD_PLUGIN)
    add(bad, BAD_CONTRACT_PLUGIN)

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", f"routes.{good}")
    plugin_routes.discover_plugin_routes()
    before = plugin_routes.snapshot()
    results = {r["label"]: r for r in plugin_routes.probe_plugin_routes()}
    assert plugin_routes.snapshot() == before, "probe 不应刷新挂载快照"
    assert results[f"routes.{good}"]["compatible"] is True
    assert results[f"routes.{good}"]["contract"] == "1.2"
    assert results[f"routes.{bad}"]["compatible"] is False
    assert "CAMWATCH_PLUGIN_ALLOWLIST" in results[f"routes.{bad}"]["reason"]

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "*")
    results = {r["label"]: r for r in plugin_routes.probe_plugin_routes()}
    assert results[f"routes.{bad}"]["compatible"] is False
    assert "主版本不兼容" in results[f"routes.{bad}"]["reason"]


def test_plugin_routes_require_auth() -> None:
    pytest.importorskip("camwatch_plugin_demo")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-routes-auth-"))
    s = _settings(tmp, auth_enabled=True)
    state = build_state(s)
    set_state(state)
    try:
        from fastapi.testclient import TestClient

        client = TestClient(create_app(s))
        assert client.get("/api/plugins").status_code == 401
        assert client.get("/api/plugins/demo/ping").status_code == 401
        assert client.get("/api/plugins/demo/ui.js").status_code == 401
        # 公开白名单不受影响
        assert client.get("/api/health").status_code == 200
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
