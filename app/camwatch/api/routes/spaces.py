"""路由域：spaces（空间 CRUD）。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from ...models import Space, SpaceBase
from ..state import StateDep
from ._common import _merge, _touch

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


@router.get("/spaces", response_model=list[Space])
def list_spaces(st: StateDep) -> list[Space]:
    return st.db.list_spaces()



@router.post("/spaces", response_model=Space)
def create_space(payload: SpaceBase, st: StateDep) -> Space:
    space = Space(**payload.model_dump())
    st.db.save_space(space)
    st.supervisor.sync()
    return space



@router.put("/spaces/{space_id}", response_model=Space)
def update_space(space_id: str, payload: dict[str, Any], st: StateDep) -> Space:
    space = st.db.get_space(space_id)
    if space is None:
        raise HTTPException(404, "空间不存在")
    space = Space(**_merge(space, payload))
    st.db.save_space(_touch(space))
    st.supervisor.sync()
    return space



@router.delete("/spaces/{space_id}")
def delete_space(space_id: str, st: StateDep) -> dict[str, bool]:
    if st.db.get_space(space_id) is None:
        raise HTTPException(404, "空间不存在")
    bound = [c.name for c in st.db.list_cameras() if c.space_id == space_id]
    if bound:
        raise HTTPException(
            400, f"空间下仍有关联摄像头（{', '.join(bound[:3])}），请先移除或改绑后再删除"
        )
    # M4：可选仓储能力 PetRepository 存在时，空间下仍有宠物档案同样拦住删除。
    list_pets = getattr(st.db, "list_pets", None)
    if callable(list_pets):
        pets = [str(getattr(p, "name", "") or "") for p in list_pets(space_id)]
        if pets:
            raise HTTPException(
                400, f"空间下仍有关联宠物（{', '.join(pets[:3])}），请先移除或改绑后再删除"
            )
    # M5：可选仓储能力 ZoneRepository 存在时，空间下仍有区域同样拦住删除。
    from ...zones import has_zone_repository

    list_zones = getattr(st.db, "list_zones", None)
    if has_zone_repository(st.db) and callable(list_zones):
        zones = [str(getattr(z, "name", "") or "") for z in list_zones(space_id)]
        if zones:
            raise HTTPException(
                400, f"空间下仍有关联区域（{', '.join(zones[:3])}），请先移除后再删除"
            )
    if not st.db.delete_space(space_id):
        raise HTTPException(404, "空间不存在")
    # M6：空间删除级联清理该空间传感器事件与最新状态（可选仓储缺失时跳过）。
    from ...sensors import cleanup_space_sensors

    cleanup_space_sensors(st.db, space_id)
    st.supervisor.sync()
    return {"ok": True}

