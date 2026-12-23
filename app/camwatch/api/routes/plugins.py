"""路由域：plugins（已挂载的第三方插件路由清单与前端面板入口）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ..plugin_routes import snapshot

router = APIRouter(prefix="/api")


@router.get("/plugins")
def list_plugins() -> list[dict[str, Any]]:
    """当前已成功挂载的插件路由清单（前端据此注册导航与动态面板）。"""
    return list(snapshot()["routes"])
