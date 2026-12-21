"""路由域：spaces（空间 CRUD）。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from ...models import Space, SpaceBase
from ..deps import get_state
from ._common import _merge, _touch

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


@router.get("/spaces", response_model=list[Space])
def list_spaces() -> list[Space]:
    return get_state().db.list_spaces()



@router.post("/spaces", response_model=Space)
def create_space(payload: SpaceBase) -> Space:
    st = get_state()
    space = Space(**payload.model_dump())
    st.db.save_space(space)
    st.supervisor.sync()
    return space



@router.put("/spaces/{space_id}", response_model=Space)
def update_space(space_id: str, payload: dict[str, Any]) -> Space:
    st = get_state()
    space = st.db.get_space(space_id)
    if space is None:
        raise HTTPException(404, "空间不存在")
    space = Space(**_merge(space, payload))
    st.db.save_space(_touch(space))
    st.supervisor.sync()
    return space



@router.delete("/spaces/{space_id}")
def delete_space(space_id: str) -> dict[str, bool]:
    st = get_state()
    if st.db.get_space(space_id) is None:
        raise HTTPException(404, "空间不存在")
    bound = [c.name for c in st.db.list_cameras() if c.space_id == space_id]
    if bound:
        raise HTTPException(
            400, f"空间下仍有关联摄像头（{', '.join(bound[:3])}），请先移除或改绑后再删除"
        )
    if not st.db.delete_space(space_id):
        raise HTTPException(404, "空间不存在")
    st.supervisor.sync()
    return {"ok": True}

