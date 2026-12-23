"""REST 路由：自动发现同包下的子域 router。

新增一个路由域文件时无需修改本文件；只需在 `camwatch/api/routes/<domain>.py`
中定义 `router = APIRouter(prefix="/api")` 并挂上端点即可自动聚合。
下划线开头的模块（如 `_common.py` 工具域）与不含 `router` 的模块会被跳过。
"""
from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType
from typing import Iterable

from fastapi import APIRouter

from ._common import _merge  # noqa: F401  (test_per_camera_track.py 依赖)
from .system import _probe_vlm  # noqa: F401  (cli.py 依赖)


def discover_routers(module_names: Iterable[str] | None = None) -> APIRouter:
    """聚合所有子域 router；跳过下划线模块与无 router 属性的模块。"""
    if module_names is None:
        module_names = (
            info.name for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name)
        )
    aggregated = APIRouter()
    for name in module_names:
        if name.startswith("_") or name == "__init__":
            continue
        mod: ModuleType = importlib.import_module(f"{__name__}.{name}")
        sub = getattr(mod, "router", None)
        if isinstance(sub, APIRouter):
            aggregated.include_router(sub)
    return aggregated


# 聚合子域 router。每个子 router 自带 prefix="/api"，故此处不再加 prefix。
router = discover_routers()
