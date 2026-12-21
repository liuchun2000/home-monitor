"""路由域：_common（阶段1 从 routes.py 机械拆出）。"""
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

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _touch(model: Any) -> Any:
    from ...models import now_iso

    model.updated_at = now_iso()
    return model



def _decode_upload_image(buf: bytes) -> Any:
    """把上传图片字节解成 OpenCV BGR ndarray（insightface/整条管道都用 BGR）。

    OpenCV 官方 wheel 不含 libheif，iPhone 拍的 HEIC/HEIF 会解成 None；
    这里用 Pillow + pillow-heif 兜底，再转成 BGR。两者都失败才返回 None。
    """
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(buf, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is not None:
        return img
    try:
        import io

        import pillow_heif
        from PIL import Image

        pillow_heif.register_heif_opener()
        with Image.open(io.BytesIO(buf)) as im:
            rgb = im.convert("RGB")
        return cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
    except Exception:  # noqa: BLE001 - 依赖缺失或格式不支持都按解码失败处理
        return None



def _merge(base: BaseModel, patch: dict[str, Any]) -> dict[str, Any]:
    """PUT 语义：只覆盖请求里出现的字段，其余保持原值。"""
    data = base.model_dump()
    for key, value in (patch or {}).items():
        if key in data and key not in {"id", "created_at"}:
            data[key] = value
    return data



def _time_bound(value: str | None, *, end_of_day: bool = False) -> str:
    try:
        return normalize_time_bound(value, end_of_day=end_of_day)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc



def _check_time_range(from_ts: str, to_ts: str) -> None:
    if not (from_ts and to_ts):
        return
    try:
        if datetime.fromisoformat(to_ts) < datetime.fromisoformat(from_ts):
            raise HTTPException(400, "结束时间不能早于开始时间")
    except ValueError as exc:
        raise HTTPException(400, f"时间范围不合法: {exc}") from exc

