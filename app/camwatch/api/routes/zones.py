"""路由域：zones（M5 空间级区域 ROI、区域绑定与 schedule 规则状态持久化）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ...models import WatchZone, WatchZoneBase, ZoneBinding, ZoneBindingBase, ZoneState
from ...zones import has_zone_repository
from ..state import AppState, StateDep
from ._common import _merge, _touch

router = APIRouter(prefix="/api")

_ZONE_REPO_ERR = "当前存储后端未实现 ZoneRepository 可选能力，区域 ROI 不可用"


def _db(st: AppState) -> Any:
    """取带 ZoneRepository 能力的存储；未实现时返回 503。"""
    if not has_zone_repository(st.db):
        raise HTTPException(503, _ZONE_REPO_ERR)
    return st.db


def _validate_space(st: AppState, space_id: str) -> None:
    if not space_id or st.db.get_space(space_id) is None:
        raise HTTPException(400, "space_id 不存在")


def _ensure_zone_name_unique(db: Any, space_id: str, name: str, *, exclude_id: str = "") -> None:
    for zone in db.list_zones(space_id):
        if zone.id != exclude_id and zone.name == name:
            raise HTTPException(400, f"同一空间下已存在同名区域（{name}）")


def _ensure_binding_refs(st: AppState, db: Any, binding: ZoneBinding, *, exclude_id: str = "") -> None:
    zone = db.get_zone(binding.zone_id)
    if zone is None:
        raise HTTPException(400, "zone_id 不存在")
    cam = st.db.get_camera(binding.camera_id)
    if cam is None:
        raise HTTPException(400, "camera_id 不存在")
    if st.db.get_rule(binding.rule_id) is None:
        raise HTTPException(400, "rule_id 不存在")
    if str(cam.space_id or "") != str(zone.space_id or ""):
        raise HTTPException(400, "区域与摄像头不在同一空间")
    for other in db.list_zone_bindings(camera_id=binding.camera_id, rule_id=binding.rule_id):
        if other.id != exclude_id:
            raise HTTPException(
                400, "该摄像头与规则已绑定区域，请先删除或修改原绑定（一条规则一路最多一个区域）"
            )


@router.get("/zones", response_model=list[WatchZone])
def list_zones(st: StateDep, space_id: str | None = None) -> list[WatchZone]:
    return _db(st).list_zones(space_id or None)


@router.post("/zones", response_model=WatchZone)
def create_zone(payload: WatchZoneBase, st: StateDep) -> WatchZone:
    db = _db(st)
    _validate_space(st, payload.space_id)
    _ensure_zone_name_unique(db, payload.space_id, payload.name)
    zone = WatchZone(**payload.model_dump())
    return db.save_zone(zone)


@router.put("/zones/{zone_id}", response_model=WatchZone)
def update_zone(zone_id: str, payload: dict[str, Any], st: StateDep) -> WatchZone:
    db = _db(st)
    zone = db.get_zone(zone_id)
    if zone is None:
        raise HTTPException(404, "区域不存在")
    try:
        updated = WatchZone(**_merge(zone, payload))
    except Exception as exc:  # noqa: BLE001 - 模型校验失败返回 400
        raise HTTPException(400, f"区域参数非法: {exc}") from exc
    _validate_space(st, updated.space_id)
    if updated.space_id != zone.space_id and db.list_zone_bindings(zone_id=zone_id):
        raise HTTPException(400, "区域已绑定摄像头，修改所属空间前请先删除绑定")
    _ensure_zone_name_unique(db, updated.space_id, updated.name, exclude_id=zone_id)
    _touch(updated)
    return db.save_zone(updated)


@router.delete("/zones/{zone_id}")
def delete_zone(zone_id: str, st: StateDep) -> dict[str, bool]:
    db = _db(st)
    if db.get_zone(zone_id) is None:
        raise HTTPException(404, "区域不存在")
    if not db.delete_zone(zone_id):
        raise HTTPException(404, "区域不存在")
    return {"ok": True}


@router.get("/zone-bindings", response_model=list[ZoneBinding])
def list_zone_bindings(
    st: StateDep,
    zone_id: str | None = None,
    camera_id: str | None = None,
    rule_id: str | None = None,
) -> list[ZoneBinding]:
    return _db(st).list_zone_bindings(
        zone_id=zone_id or None, camera_id=camera_id or None, rule_id=rule_id or None
    )


@router.post("/zone-bindings", response_model=ZoneBinding)
def create_zone_binding(payload: ZoneBindingBase, st: StateDep) -> ZoneBinding:
    db = _db(st)
    binding = ZoneBinding(**payload.model_dump())
    _ensure_binding_refs(st, db, binding)
    # 改绑/新绑后清掉该摄像头+规则的旧状态，状态机从首次观测重新建立基线。
    db.delete_zone_state(binding.camera_id, binding.rule_id)
    return db.save_zone_binding(binding)


@router.put("/zone-bindings/{binding_id}", response_model=ZoneBinding)
def update_zone_binding(binding_id: str, payload: dict[str, Any], st: StateDep) -> ZoneBinding:
    db = _db(st)
    binding = db.get_zone_binding(binding_id)
    if binding is None:
        raise HTTPException(404, "区域绑定不存在")
    try:
        updated = ZoneBinding(**_merge(binding, payload))
    except Exception as exc:  # noqa: BLE001 - 模型校验失败返回 400
        raise HTTPException(400, f"区域绑定参数非法: {exc}") from exc
    _ensure_binding_refs(st, db, updated, exclude_id=binding_id)
    if (updated.camera_id, updated.rule_id) != (binding.camera_id, binding.rule_id) or (
        updated.zone_id != binding.zone_id
    ):
        db.delete_zone_state(binding.camera_id, binding.rule_id)
        db.delete_zone_state(updated.camera_id, updated.rule_id)
    _touch(updated)
    return db.save_zone_binding(updated)


@router.delete("/zone-bindings/{binding_id}")
def delete_zone_binding(binding_id: str, st: StateDep) -> dict[str, bool]:
    db = _db(st)
    binding = db.get_zone_binding(binding_id)
    if binding is None:
        raise HTTPException(404, "区域绑定不存在")
    if not db.delete_zone_binding(binding_id):
        raise HTTPException(404, "区域绑定不存在")
    db.delete_zone_state(binding.camera_id, binding.rule_id)
    return {"ok": True}


@router.get("/zone-states", response_model=list[ZoneState])
def list_zone_states(st: StateDep, camera_id: str | None = None) -> list[ZoneState]:
    return _db(st).list_zone_states(camera_id=camera_id or None)


@router.delete("/zone-states/{camera_id}/{rule_id}")
def delete_zone_state(camera_id: str, rule_id: str, st: StateDep) -> dict[str, Any]:
    """清除持久化规则状态；运行中的 worker 同步清空内存 last_verdict（下一次判定视为首次）。"""
    db = _db(st)
    deleted = db.delete_zone_state(camera_id, rule_id)
    runtime_reset = False
    worker = getattr(st.supervisor, "workers", {}).get(camera_id)
    if worker is not None:
        rt = getattr(worker, "runtimes", {}).get(rule_id)
        if rt is not None:
            rt.last_verdict = None
            runtime_reset = True
    return {"ok": True, "deleted": bool(deleted), "runtime_reset": runtime_reset}
