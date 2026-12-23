"""REST 路由自动发现验收（阶段 C）。"""
from __future__ import annotations

import importlib
import pkgutil
from types import SimpleNamespace

import pytest
from fastapi import APIRouter

from camwatch.api import routes


def _routes_of(router: APIRouter) -> set[tuple[str, str]]:
    snap: set[tuple[str, str]] = set()
    for r in router.routes:
        if hasattr(r, "methods") and hasattr(r, "path"):
            for method in r.methods or set():
                if method not in {"HEAD", "OPTIONS"}:
                    snap.add((method, r.path))
    return snap


def test_discover_routers_filters_private_and_no_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """下划线工具域与无 router 属性的模块都被跳过，新域文件自动聚合。"""
    alpha = APIRouter(prefix="/api")
    beta = APIRouter(prefix="/api")
    common = APIRouter(prefix="/api")

    @alpha.get("/alpha")
    def _a() -> None:
        return None

    @beta.get("/beta")
    def _b() -> None:
        return None

    @common.get("/should_not_appear")
    def _c() -> None:
        return None

    fakes = {
        "camwatch.api.routes._common": SimpleNamespace(router=common),
        "camwatch.api.routes.alpha": SimpleNamespace(router=alpha),
        "camwatch.api.routes.utils": SimpleNamespace(),
        "camwatch.api.routes.beta": SimpleNamespace(router=beta),
    }
    monkeypatch.setattr(importlib, "import_module", fakes.__getitem__)

    agg = routes.discover_routers(["_common", "alpha", "utils", "beta"])
    assert _routes_of(agg) == {("GET", "/api/alpha"), ("GET", "/api/beta")}


def test_aggregated_router_matches_domain_modules() -> None:
    """实际聚合路由等于所有子域 router 的并集，且不含 _common 工具域。"""
    expected: set[tuple[str, str]] = set()
    for info in pkgutil.iter_modules(routes.__path__):
        if info.name.startswith("_") or info.name == "__init__":
            continue
        mod = importlib.import_module(f"camwatch.api.routes.{info.name}")
        sub = getattr(mod, "router", None)
        if isinstance(sub, APIRouter):
            expected |= _routes_of(sub)
    assert _routes_of(routes.router) == expected
    assert _routes_of(routes._common.router) == set()
    assert callable(routes._merge)
    assert callable(routes._probe_vlm)
