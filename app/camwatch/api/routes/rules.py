"""路由域：rules（事件规则 CRUD 与预设）。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from ...models import EventRule, EventRuleBase
from ..state import StateDep
from ._common import _merge, _touch

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


@router.get("/rules", response_model=list[EventRule])
def list_rules(st: StateDep) -> list[EventRule]:
    return st.db.list_rules()



@router.post("/rules", response_model=EventRule)
def create_rule(payload: EventRuleBase, st: StateDep) -> EventRule:
    rule = EventRule(**payload.model_dump())
    st.db.save_rule(rule)
    st.supervisor.sync()
    return rule



@router.put("/rules/{rule_id}", response_model=EventRule)
def update_rule(rule_id: str, payload: dict[str, Any], st: StateDep) -> EventRule:
    rule = st.db.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "规则不存在")
    rule = EventRule(**_merge(rule, payload))
    st.db.save_rule(_touch(rule))
    st.supervisor.sync()
    return rule



@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str, st: StateDep) -> dict[str, bool]:
    if not st.db.delete_rule(rule_id):
        raise HTTPException(404, "规则不存在")
    # M5：清掉引用该规则的区域绑定与规则状态（无 ZoneRepository 能力时自动跳过）。
    from ...zones import cleanup_rule_zones

    cleanup_rule_zones(st.db, rule_id)
    st.supervisor.sync()
    return {"ok": True}

