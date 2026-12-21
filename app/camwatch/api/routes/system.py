"""路由域：system（阶段1 从 routes.py 机械拆出）。"""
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
from ...rule_specs import (
    DEFAULT_PROMPT, DEFAULT_VLM_SCHEMA, PRESET_RULES, rule_schema_payload,
)
from ...streaming.source import VideoStream, resolve_url
from ...timeutil import get_timezone_name, normalize_time_bound, now_local
from ..deps import AppState, get_state
from ._common import _merge  # noqa: F401（兼容旧 import）

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _probe_vlm(settings: Any, stub: bool) -> tuple[bool, str]:
    """D14：轻量探测 OpenAI 兼容 VLM 服务是否真的可达（短超时，不阻塞界面）。"""
    if stub:
        return True, "演示模式：使用 StubVlm"
    try:
        import httpx

        resp = httpx.get(
            f"{settings.vlm_base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {settings.vlm_api_key}"},
            timeout=1.5,
        )
        if resp.status_code == 200:
            return True, ""
        return False, f"VLM 服务返回 HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        return False, f"VLM 服务不可达: {exc}"



def _health_payload(st: AppState) -> dict[str, Any]:
    comp = st.component_status()
    vlm_ok, vlm_error = _probe_vlm(st.settings, st.stub)
    mode = str(getattr(st.settings, "preview_mode", "auto") or "auto").lower()
    if mode not in ("auto", "hls", "snapshot"):
        mode = "auto"
    return {
        "ok": True,
        "stub": st.stub,
        "version": "0.2.0",
        "timezone": get_timezone_name(),
        # ONVIF 发现的默认网段（CAMWATCH_ONVIF_NETWORK），供前端预填；可能为空。
        "onvif_network": st.settings.onvif_network,
        "pose": type(st.pose).__name__ if st.pose else None,
        "face": type(st.face).__name__ if st.face else None,
        # D3/D14：把"声明启用"与"真正可用"分开暴露
        "pose_ready": comp["pose_ready"],
        "face_ready": comp["face_ready"],
        "detector_ready": comp["detector_ready"],
        "vlm_reachable": vlm_ok,
        "vlm_error": vlm_error,
        # C3：全局 VLM 队列的实时状态（未装配时为 None）
        "vlm_queue": st.vlm_executor.stats() if st.vlm_executor is not None else None,
        "errors": comp["errors"],
        # G 组：前端实时预览配置（auto/hls/snapshot + HLS 基地址）
        "preview": {
            "mode": mode,
            "hls_base_url": getattr(st.settings, "hls_base_url", ""),
        },
        # D 组：片段存储用量 + 录制运行态（供运维与健康告警查看）
        "storage": st.recorder.storage_status() if st.recorder is not None else None,
        "recording": st.recorder.stats() if st.recorder is not None else None,
    }



@router.get("/health")
def health() -> dict[str, Any]:
    return _health_payload(get_state())



@router.get("/health/alerts")
def health_alerts() -> dict[str, Any]:
    """E 组：系统健康告警接口（摄像头离线/画面卡死/VLM 不可达/片段存储水位）。

    按需评估：调用方按自身频率轮询，持续时间达 health_sustain_s 后进入 alerts，
    未达阈值进入 pending，条件消失记录 recovered。本版本只提供接口，不推送/不建页面。
    """
    st = get_state()
    info = _health_payload(st)
    rows = st.supervisor.all_status()
    monitor = st.health_monitor
    if monitor is None:
        from ...health import HealthMonitor

        monitor = HealthMonitor(st.settings)
        st.health_monitor = monitor
    return monitor.evaluate(rows, info, info.get("storage"))



class DashboardIn(BaseModel):
    """看板上的摄像头 id（按展示顺序）。整体替换语义。"""

    camera_ids: list[str] = Field(default_factory=list)



@router.get("/dashboard", response_model=list[str])
def get_dashboard() -> list[str]:
    """返回看板摄像头 id 列表。

    摄像头可能已被删除，读取时顺手剔除失效条目并回写，避免前端拿到幽灵 id。
    """
    st = get_state()
    ids = st.db.list_dashboard()
    existing = {c.id for c in st.db.list_cameras()}
    valid = [cid for cid in ids if cid in existing]
    if len(valid) != len(ids):
        st.db.set_dashboard(valid)
    return valid



@router.put("/dashboard", response_model=list[str])
def set_dashboard(payload: DashboardIn) -> list[str]:
    """整体设置看板：摄像头须存在、去重保序、最多 9 路。"""
    st = get_state()
    existing = {c.id for c in st.db.list_cameras()}
    for cid in payload.camera_ids:
        if cid not in existing:
            raise HTTPException(400, f"摄像头不存在: {cid}")
    unique = list(dict.fromkeys(payload.camera_ids))  # 去重保序
    if len(unique) > DASHBOARD_MAX_CAMERAS:
        raise HTTPException(400, f"看板最多 {DASHBOARD_MAX_CAMERAS} 路摄像头")
    return st.db.set_dashboard(unique)



@router.get("/meta/defaults")
def get_defaults() -> dict[str, Any]:
    """新建规则用的默认契约/提示词，唯一来源 rule_specs.py。

    前端不再硬编码 VLM schema：新建规则时拉本端点，避免前后端两处定义漂移。
    同时返回预置规则 id 列表，便于前端/脚本核对。
    """
    return {
        "vlm_schema": DEFAULT_VLM_SCHEMA,
        "vlm_prompt": DEFAULT_PROMPT,
        "preset_rule_ids": [r["id"] for r in PRESET_RULES],
    }


@router.get("/schema/rules")
def get_rule_schema() -> dict[str, Any]:
    """规则字段元数据（唯一来源 rule_specs.py）：字段类型/边界/联动 + 预置规则 + 默认契约。

    供前端自动渲染规则配置表单（前端 rules.js 在启动时拉取并派生字段/边界/门控/关联说明），
    字段定义只维护这一处，避免前后端各存一份硬编码。
    """
    return rule_schema_payload()


@router.get("/status")
def pipeline_status() -> list[dict[str, Any]]:
    """P1：把全局 VLM 队列（含趋势告警）与 worker 的延迟队列随状态一并返回。

    之前 vlm_queue 只在 /api/health 里，前端 reloadAll() 只取 stub/timezone，
    运行状态页完全看不到排队与积压；现在每个摄像头状态都带同一份全局队列快照。
    """
    st = get_state()
    rows = [s.model_dump() for s in st.supervisor.all_status()]
    vq = st.vlm_executor.stats() if st.vlm_executor is not None else None
    for row in rows:
        row["vlm_queue"] = vq
        if vq and vq.get("backlog_alert"):
            row["queue_alert"] = vq.get("backlog_reason", "")
        else:
            row["queue_alert"] = ""
        # A 组：通知策略运行态（当前是否静默、今日抑制条数），供运行状态页展示。
        if st.policy_notifier is not None:
            row["notify"] = st.policy_notifier.describe(row.get("camera_id", ""))
        else:
            row["notify"] = None
    return rows



@router.post("/pipeline/sync")
def pipeline_sync() -> dict[str, Any]:
    st = get_state()
    states = st.supervisor.sync()
    return {"ok": True, "workers": states, "at": time.time()}

