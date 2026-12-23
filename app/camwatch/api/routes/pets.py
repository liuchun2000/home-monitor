"""路由域：pets（M4 宠物档案 CRUD、跨摄像头状态、观测录入与手动评估）。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...models import PetEvent, PetObservation, PetProfile, PetProfileBase, now_iso
from ...pets import PetPresenceService
from ..state import AppState, StateDep
from ._common import _merge, _time_bound, _touch

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _service(st: AppState) -> PetPresenceService:
    """取宠物服务；未经 build_state 装配时按当前状态懒构造，仓储未实现返回 503。"""
    svc = st.pets
    if svc is None:
        svc = PetPresenceService(st.settings, st.db, st.event_bus)
        st.pets = svc
    if not svc.available:
        raise HTTPException(
            503, "当前存储后端未实现 PetRepository 可选能力，宠物状态机不可用"
        )
    return svc


def _validate_space(st: AppState, space_id: str) -> None:
    if not space_id or st.db.get_space(space_id) is None:
        raise HTTPException(400, "space_id 不存在")


def _ensure_unique(
    svc: PetPresenceService, space_id: str, species: str, reid_key: str,
    *, exclude_id: str = "",
) -> None:
    """同空间 + 同物种 + 同 reid_key 只能有一个档案（空 reid_key = 物种级归组）。"""
    for item in svc.list_pets(space_id):
        if item.id == exclude_id:
            continue
        if item.species == species and (item.reid_key or "") == (reid_key or ""):
            raise HTTPException(
                400,
                "同一空间/物种/reid_key 的宠物档案已存在；个体请设置不同 reid_key，"
                "或直接编辑现有档案",
            )


@router.get("/pets", response_model=list[PetProfile])
def list_pets(st: StateDep, space_id: str | None = None) -> list[PetProfile]:
    return _service(st).list_pets(space_id or None)


@router.post("/pets", response_model=PetProfile)
def create_pet(payload: PetProfileBase, st: StateDep) -> PetProfile:
    svc = _service(st)
    _validate_space(st, payload.space_id)
    pet = PetProfile(**payload.model_dump())
    _ensure_unique(svc, pet.space_id, pet.species, pet.reid_key)
    return svc.save_pet(pet)


@router.get("/pets/status")
def pet_status(st: StateDep, space_id: str | None = None) -> list[dict[str, Any]]:
    """档案 + 当前状态（unknown/home/lost、最后见到摄像头与时刻、生效丢失阈值）。"""
    return _service(st).status(space_id or None)


@router.get("/pets/events", response_model=list[PetEvent])
def pet_events(
    st: StateDep,
    pet_id: str | None = None,
    space_id: str | None = None,
    limit: int = 100,
) -> list[PetEvent]:
    return _service(st).list_events(
        pet_id=pet_id or None, space_id=space_id or None,
        limit=max(1, min(int(limit), 500)),
    )


class PetObserveIn(BaseModel):
    """手动/外部宠物观测：给 space_id 或 camera_id（摄像头自动带出所属空间）。"""

    space_id: str = ""
    camera_id: str = ""
    species: str = "cat"
    identity: str = ""
    ts: str = ""


def _resolve_obs_scope(payload: PetObserveIn, st: AppState) -> tuple[str, str]:
    space_id = payload.space_id.strip()
    camera_id = payload.camera_id.strip()
    if camera_id:
        cam = st.db.get_camera(camera_id)
        if cam is None:
            raise HTTPException(404, "摄像头不存在")
        if space_id and space_id != cam.space_id:
            raise HTTPException(400, "camera_id 与 space_id 不一致")
        return str(cam.space_id or ""), camera_id
    if not space_id:
        raise HTTPException(400, "需要 space_id 或 camera_id")
    _validate_space(st, space_id)
    return space_id, ""


@router.post("/pets/observe")
def observe_pet(payload: PetObserveIn, st: StateDep) -> dict[str, Any]:
    """记录一次宠物观测（等价于一次 pet_appear 事件派生）：刷新最后见到并在回家时派发事件。"""
    svc = _service(st)
    space_id, camera_id = _resolve_obs_scope(payload, st)
    ts = _time_bound(payload.ts) if payload.ts.strip() else now_iso()
    try:
        obs = PetObservation(
            space_id=space_id, camera_id=camera_id, species=payload.species,
            identity=payload.identity, ts=ts,
        )
    except Exception as exc:  # noqa: BLE001 - 模型校验失败返回 400 而非 500
        raise HTTPException(400, f"观测参数非法: {exc}") from exc
    return {"ok": True, "events": svc.observe(obs)}


@router.post("/pets/evaluate")
def evaluate_pets(st: StateDep) -> dict[str, Any]:
    """立即按丢失阈值评估一次：超时未见转 lost 并派发 pet_lost。"""
    svc = _service(st)
    return {"ok": True, "events": svc.evaluate(), "at": now_iso()}


@router.put("/pets/{pet_id}", response_model=PetProfile)
def update_pet(pet_id: str, payload: dict[str, Any], st: StateDep) -> PetProfile:
    svc = _service(st)
    pet = svc.get_pet(pet_id)
    if pet is None:
        raise HTTPException(404, "宠物档案不存在")
    try:
        updated = PetProfile(**_merge(pet, payload))
    except Exception as exc:  # noqa: BLE001 - 参数校验失败返回 400
        raise HTTPException(400, f"宠物档案参数非法: {exc}") from exc
    _touch(updated)
    _validate_space(st, updated.space_id)
    _ensure_unique(
        svc, updated.space_id, updated.species, updated.reid_key, exclude_id=pet_id
    )
    svc.save_pet(updated)
    identity_changed = (
        updated.space_id != pet.space_id
        or updated.species != pet.species
        or updated.reid_key != pet.reid_key
    )
    if identity_changed:
        # 空间/物种/个体键变化后旧观测不再归属该档案：清空当前状态（保留历史事件）。
        svc.reset(pet_id)
    return updated


@router.delete("/pets/{pet_id}")
def delete_pet(pet_id: str, st: StateDep) -> dict[str, bool]:
    svc = _service(st)
    if svc.get_pet(pet_id) is None:
        raise HTTPException(404, "宠物档案不存在")
    if not svc.delete_pet(pet_id):
        raise HTTPException(404, "宠物档案不存在")
    return {"ok": True}


@router.post("/pets/{pet_id}/reset")
def reset_pet(pet_id: str, st: StateDep) -> dict[str, Any]:
    svc = _service(st)
    if svc.get_pet(pet_id) is None:
        raise HTTPException(404, "宠物档案不存在")
    svc.reset(pet_id)
    return {"ok": True, "pet_id": pet_id}
