"""路由域：rules（阶段1 从 routes.py 机械拆出）。"""
from __future__ import annotations

import csv
import io
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ...db import DASHBOARD_MAX_CAMERAS
from ...discovery import (
    DEFAULT_PORTS as ONVIF_DEFAULT_PORTS,
    discover as onvif_discover,
    get_stream_uris as onvif_get_stream_uris,
)
from ...evaluation import (
    EVAL_EXPORT_COLUMNS,
    INCIDENT_EXPORT_COLUMNS,
    evaluation_export_row,
    incident_export_row,
    miss_report_export_row,
    summarize,
)
from ...models import (
    AnnotationEvent,
    AnnotationLabel,
    Camera,
    CameraBase,
    EventRule,
    EventRuleBase,
    Incident,
    MissReport,
    MissReportKind,
    Space,
    SpaceBase,
)
from ...recording import resolve_clip_path
from ...rule_specs import DEFAULT_PROMPT, DEFAULT_VLM_SCHEMA, PRESET_RULES
from ...streaming.source import VideoStream, resolve_url
from ...timeutil import get_timezone_name, normalize_time_bound, now_local
from ..deps import AppState, get_state

from ._common import _merge, _touch

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


@router.get("/rules", response_model=list[EventRule])
def list_rules() -> list[EventRule]:
    return get_state().db.list_rules()



@router.post("/rules", response_model=EventRule)
def create_rule(payload: EventRuleBase) -> EventRule:
    st = get_state()
    rule = EventRule(**payload.model_dump())
    st.db.save_rule(rule)
    st.supervisor.sync()
    return rule



@router.put("/rules/{rule_id}", response_model=EventRule)
def update_rule(rule_id: str, payload: dict[str, Any]) -> EventRule:
    st = get_state()
    rule = st.db.get_rule(rule_id)
    if rule is None:
        raise HTTPException(404, "规则不存在")
    rule = EventRule(**_merge(rule, payload))
    st.db.save_rule(_touch(rule))
    st.supervisor.sync()
    return rule



@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str) -> dict[str, bool]:
    st = get_state()
    if not st.db.delete_rule(rule_id):
        raise HTTPException(404, "规则不存在")
    st.supervisor.sync()
    return {"ok": True}

