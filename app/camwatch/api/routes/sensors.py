"""路由域：sensors（M6 外部传感器输入：事件历史、最新状态与状态清除）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ...models import SensorEvent, SensorReadingBase, SensorState
from ...sensors import SensorFusionService
from ..state import AppState, StateDep

router = APIRouter(prefix="/api")

_SENSOR_REPO_ERR = "当前存储后端未实现 SensorRepository 可选能力，传感器融合不可用"


def _service(st: AppState) -> SensorFusionService:
    """取传感器服务；未经 build_state 装配时按当前状态懒构造，仓储未实现返回 503。"""
    svc = st.sensors
    if svc is None:
        svc = SensorFusionService(
            st.settings, st.db, st.event_bus,
            worker_lookup=lambda: getattr(st.supervisor, "workers", {}),
        )
        st.sensors = svc
    if not svc.available:
        raise HTTPException(503, _SENSOR_REPO_ERR)
    return svc


@router.get("/sensors/events", response_model=list[SensorEvent])
def list_sensor_events(
    st: StateDep,
    space_id: str | None = None,
    zone_id: str | None = None,
    sensor_id: str | None = None,
    kind: str | None = None,
    limit: int = 100,
) -> list[SensorEvent]:
    return _service(st).list_events(
        space_id=space_id or None, zone_id=zone_id or None,
        sensor_id=sensor_id or None, kind=(kind or "").strip().lower() or None,
        limit=limit,
    )


@router.post("/sensors/events")
def ingest_sensor_event(payload: SensorReadingBase, st: StateDep) -> dict[str, Any]:
    """传感器读数输入（HTTP；与 MQTT 订阅同口径）：落历史与最新状态并应用规则融合。"""
    svc = _service(st)
    try:
        return svc.ingest(payload)
    except ValueError as exc:
        raise HTTPException(400, f"传感器事件非法: {exc}") from exc


@router.get("/sensors/states", response_model=list[SensorState])
def list_sensor_states(
    st: StateDep,
    space_id: str | None = None,
    zone_id: str | None = None,
    kind: str | None = None,
) -> list[SensorState]:
    return _service(st).list_states(
        space_id=space_id or None, zone_id=zone_id or None,
        kind=(kind or "").strip().lower() or None,
    )


@router.delete("/sensors/states/{space_id}/{sensor_id}")
def delete_sensor_state(space_id: str, sensor_id: str, st: StateDep) -> dict[str, Any]:
    """清除该传感器最新状态（保留历史事件），并同步清空运行中 worker 的传感器上下文。"""
    return _service(st).reset_state(space_id, sensor_id)
