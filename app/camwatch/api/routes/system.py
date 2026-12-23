"""路由域：system（健康检查、状态、看板、示例数据与系统配置）。"""
from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ... import __version__
from ...db import DASHBOARD_MAX_CAMERAS
from ...ha import ha_discovery_stats, ha_notifier_stats
from ...rule_specs import (
    DEFAULT_PROMPT,
    DEFAULT_VLM_SCHEMA,
    PRESET_RULES,
    rule_schema_payload,
)
from ...sensors import sensor_health
from ...timeutil import get_timezone_name
from ...zones import zone_health
from ..plugin_routes import snapshot as plugin_snapshot
from ..state import AppState, StateDep
from ._common import _merge  # noqa: F401 - 兼容旧 import（tests/test_per_camera_track.py）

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



def _plugin_allowlist() -> list[str]:
    """当前生效的第三方插件入口白名单（空列表=不限制）。"""
    try:
        from ...registry import plugin_allowlist

        return plugin_allowlist()
    except Exception:  # noqa: BLE001 - 健康接口不应因读取环境配置失败
        return []


def _health_payload(st: AppState) -> dict[str, Any]:
    comp = st.component_status()
    vlm_ok, vlm_error = _probe_vlm(st.settings, st.stub)
    mode = str(getattr(st.settings, "preview_mode", "auto") or "auto").lower()
    if mode not in ("auto", "hls", "snapshot"):
        mode = "auto"
    sensor_svc = getattr(st, "sensors", None)
    sensors_info: dict[str, Any]
    if sensor_svc is not None:
        sensors_info = sensor_svc.stats()
    else:
        sensors_info = {
            **sensor_health(st.db),
            "enabled": bool(getattr(st.settings, "sensor_fusion_enabled", True)),
            "fusion_enabled": bool(getattr(st.settings, "sensor_fusion_enabled", True)),
        }
    ha_svc = getattr(st, "ha", None)
    ha_info: dict[str, Any]
    if ha_svc is not None:
        ha_info = ha_svc.stats()
    else:
        ha_info = {
            "discovery": ha_discovery_stats(st.settings),
            "notify": ha_notifier_stats(getattr(st, "notifier", None), st.settings),
        }
    return {
        "ok": True,
        "stub": st.stub,
        "version": __version__,
        "timezone": get_timezone_name(),
        # ONVIF 发现的默认网段（CAMWATCH_ONVIF_NETWORK），供前端预填；可能为空。
        "onvif_network": st.settings.onvif_network,
        "pose": type(getattr(st.pose, "inner", st.pose)).__name__ if st.pose else None,
        "face": type(getattr(st.face, "inner", st.face)).__name__ if st.face else None,
        # D3/D14：把"声明启用"与"真正可用"分开暴露
        "pose_ready": comp["pose_ready"],
        "face_ready": comp["face_ready"],
        "detector_ready": comp["detector_ready"],
        "vlm_reachable": vlm_ok,
        "vlm_error": vlm_error,
        # C3：全局 VLM 队列的实时状态（未装配时为 None）
        "vlm_queue": st.vlm_executor.stats() if st.vlm_executor is not None else None,
        # 1.5：事件总线运行态（模式/队列深度/丢弃/处理器错误与耗时）
        "event_bus": st.event_bus.stats() if st.event_bus is not None else None,
        "errors": comp["errors"],
        # 插件可观测性：契约版本、当前每类生效的实现名/声明契约、可用列表与可选能力
        "components": {
            "contract_version": comp["contract_version"],
            "impls": comp["impls"],
            "contracts": comp["contracts"],
            "available": comp["available"],
            "capabilities": comp["capabilities"],
            "errors": comp["errors"],
            # 1.5：契约深度校验报告 / 实现来源审计 / 守卫运行态 / 插件白名单
            "validation": comp.get("validation", {}),
            "sources": comp.get("sources", {}),
            "guards": comp.get("guards", {}),
            "members": comp.get("members", {}),
            "allowlist": _plugin_allowlist(),
        },
        # 插件可观测性：已挂载的插件路由 + 第三方事件订阅者（camwatch.events）及各自失败原因
        "plugins": {
            **plugin_snapshot(),
            "event_subscribers": list(st.event_subscribers),
            "event_errors": dict(st.event_subscriber_errors),
            "allowlist": _plugin_allowlist(),
        },
        # G 组：前端实时预览配置（auto/hls/snapshot + HLS 基地址）
        "preview": {
            "mode": mode,
            "hls_base_url": getattr(st.settings, "hls_base_url", ""),
        },
        # D 组：片段存储用量 + 录制运行态（供运维与健康告警查看）
        "storage": st.recorder.storage_status() if st.recorder is not None else None,
        "recording": st.recorder.stats() if st.recorder is not None else None,
        # M4：宠物丢失跨摄像头状态机（可用性/解析器/订阅与后台线程/事件计数）
        "pets": st.pets.stats() if st.pets is not None else {"available": False},
        # M5：空间级区域 ROI 与规则状态持久化（可选仓储能力 + 开关 + 计数）
        "zones": {
            **zone_health(st.db),
            "roi_enabled": bool(getattr(st.settings, "zone_roi_enabled", True)),
            "rule_state_persist": bool(getattr(st.settings, "rule_state_persist", True)),
        },
        # M6：外部传感器输入与融合（可选仓储能力 + 开关 + 计数 + MQTT 订阅状态）
        "sensors": sensors_info,
        # M7：Home Assistant 原生集成（MQTT Discovery 发布状态 + HA 服务通知通道统计）
        "home_assistant": ha_info,
    }



@router.get("/health")
def health(st: StateDep) -> dict[str, Any]:
    return _health_payload(st)



@router.get("/health/alerts")
def health_alerts(st: StateDep) -> dict[str, Any]:
    """E 组：系统健康告警接口（摄像头离线/画面卡死/VLM 不可达/片段存储水位）。

    按需评估：调用方按自身频率轮询，持续时间达 health_sustain_s 后进入 alerts，
    未达阈值进入 pending，条件消失记录 recovered。本版本只提供接口，不推送/不建页面。
    """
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
def get_dashboard(st: StateDep) -> list[str]:
    """返回看板摄像头 id 列表。

    摄像头可能已被删除，读取时顺手剔除失效条目并回写，避免前端拿到幽灵 id。
    """
    ids = st.db.list_dashboard()
    existing = {c.id for c in st.db.list_cameras()}
    valid = [cid for cid in ids if cid in existing]
    if len(valid) != len(ids):
        st.db.set_dashboard(valid)
    return valid



@router.put("/dashboard", response_model=list[str])
def set_dashboard(payload: DashboardIn, st: StateDep) -> list[str]:
    """整体设置看板：摄像头须存在、去重保序、最多 9 路。"""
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
def pipeline_status(st: StateDep) -> list[dict[str, Any]]:
    """P1：把全局 VLM 队列（含趋势告警）与 worker 的延迟队列随状态一并返回。

    之前 vlm_queue 只在 /api/health 里，前端 reloadAll() 只取 stub/timezone，
    运行状态页完全看不到排队与积压；现在每个摄像头状态都带同一份全局队列快照。
    """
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
def pipeline_sync(st: StateDep) -> dict[str, Any]:
    states = st.supervisor.sync()
    return {"ok": True, "workers": states, "at": time.time()}


class ReloadComponentsIn(BaseModel):
    """组件热重载请求：impls 可按 kind 指定新实现（字符串/列表），kinds 可限定范围。"""

    impls: dict[str, str | list[str]] = Field(default_factory=dict)
    kinds: list[str] = Field(default_factory=list)


@router.post("/admin/components/reload")
def reload_components_route(payload: ReloadComponentsIn, st: StateDep) -> dict[str, Any]:
    """1.5：原子热重载已装配组件实现（预校验 → 替换引用 → 重建 worker → 关闭旧实例）。

    失败（未知 kind/实现不可用/契约不兼容）返回 400 且旧组件保持不变。
    stream/tracker/clip_encoder 请用 Camera.component_overrides 按路热生效或重启。
    """
    from ...reload import ReloadError, reload_components

    try:
        return reload_components(st, payload.impls, payload.kinds or None)
    except ReloadError as exc:
        raise HTTPException(400, str(exc)) from exc

