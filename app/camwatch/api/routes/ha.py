"""路由域：ha（M7 Home Assistant Discovery 手动刷新）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ..state import StateDep

router = APIRouter(prefix="/api")


@router.post("/ha/discovery/refresh")
def refresh_ha_discovery(st: StateDep) -> dict[str, Any]:
    """重新发布 HA Discovery 配置与当前传感器状态（清理已删除实体）。

    未装配 503；Discovery 未启用 400；已启用但未连上 MQTT 503（附 last_error）。
    """
    ha = getattr(st, "ha", None)
    if ha is None:
        raise HTTPException(503, "HA Discovery 服务未装配")
    result = ha.refresh()
    if not result.get("ok"):
        if not ha.enabled:
            raise HTTPException(400, str(result.get("error") or "HA Discovery 未启用"))
        raise HTTPException(503, str(result.get("error") or "HA Discovery 不可用"))
    return result
