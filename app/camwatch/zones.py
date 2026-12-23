"""空间级区域 ROI 与规则状态持久化工具（M5）。

- 区域（``WatchZone``）归属空间，归一化多边形坐标；按「摄像头 + 规则」绑定
  （``ZoneBinding``，一条规则一路最多一个区域）。schedule 规则（窗户/漏水）命中
  启用绑定时，先裁剪到区域外接矩形（含外扩）再做无变化门控与送 VLM。
- 规则状态（``ZoneState.last_verdict``）可选持久化到 ``ZoneRepository``：worker 重建
  或进程重启后延续状态翻转基线（已开窗不重复告警、关窗/恢复不漏报）。
- ``ZoneRepository`` 是**可选能力协议**（不并入 ``Storage``）：存储未实现时区域
  接口 503、裁剪与持久化优雅退回（全幅 + 内存状态），其余功能不受影响。
"""

from __future__ import annotations

import logging
from typing import Any

from .models import WatchZone, ZoneState, now_iso, zone_bbox

__all__ = [
    "ZONE_REPO_METHODS", "has_zone_repository", "crop_frame_to_zone",
    "load_camera_zones", "zone_for_rule", "restore_rule_verdicts",
    "persist_rule_verdict", "zone_health", "cleanup_camera_zones",
    "cleanup_rule_zones",
]

logger = logging.getLogger(__name__)

ZONE_REPO_METHODS = (
    "list_zones", "get_zone", "save_zone", "delete_zone",
    "list_zone_bindings", "get_zone_binding", "save_zone_binding", "delete_zone_binding",
    "get_zone_state", "list_zone_states", "save_zone_state",
    "delete_zone_state", "delete_zone_states_for_camera",
)


def has_zone_repository(db: Any) -> bool:
    """按方法可调用性探测可选仓储能力 ``ZoneRepository``（不要求继承）。"""
    return all(callable(getattr(db, name, None)) for name in ZONE_REPO_METHODS)


def crop_frame_to_zone(
    frame: Any, zone: WatchZone, *, pad: float = 0.1
) -> tuple[Any, dict[str, Any]]:
    """按区域多边形外接矩形裁剪帧（含外扩）；无法裁剪时原样返回 ``(frame, {})``。

    返回证据摘要（写入 ``evidence.gates.zone``）：区域 id/名称/类型、归一化外接矩形、
    像素裁剪框与原帧尺寸。裁剪失败（无 shape / 空区域 / 假帧）不报错，退回全幅。
    """
    if frame is None:
        return frame, {}
    shape = getattr(frame, "shape", None)
    if not shape or len(shape) < 2:
        return frame, {}
    try:
        h, w = int(shape[0]), int(shape[1])
    except (TypeError, ValueError):
        return frame, {}
    if h <= 0 or w <= 0:
        return frame, {}
    x1, y1, x2, y2 = zone_bbox(zone.points)
    pad_n = max(0.0, float(pad))
    pad_x = pad_n * (x2 - x1)
    pad_y = pad_n * (y2 - y1)
    px1 = max(0, int((x1 - pad_x) * w))
    py1 = max(0, int((y1 - pad_y) * h))
    px2 = min(w, int(round((x2 + pad_x) * w)))
    py2 = min(h, int(round((y2 + pad_y) * h)))
    if px2 - px1 < 2 or py2 - py1 < 2:
        return frame, {}
    try:
        cropped = frame[py1:py2, px1:px2]
    except Exception:  # noqa: BLE001 - 非 ndarray/假帧退回全幅
        return frame, {}
    if getattr(cropped, "size", 0) == 0:
        return frame, {}
    note: dict[str, Any] = {
        "zone_id": zone.id, "zone_name": zone.name, "zone_kind": zone.kind,
        "bbox_norm": [x1, y1, x2, y2],
        "crop_px": [px1, py1, px2, py2],
        "frame_wh": [w, h], "pad": pad_n,
    }
    return cropped, note


def _enabled_binding_zone(db: Any, binding: Any, zones: dict[str, WatchZone]) -> WatchZone | None:
    if not bool(getattr(binding, "enabled", False)):
        return None
    zone = zones.get(str(getattr(binding, "zone_id", "") or ""))
    if zone is None or not bool(zone.enabled):
        return None
    return zone


def load_camera_zones(db: Any, camera_id: str, rule_ids: list[str]) -> dict[str, WatchZone]:
    """加载该摄像头按规则生效的区域（仅启用绑定 + 启用区域）；失败返回空（全幅）。"""
    if not has_zone_repository(db):
        return {}
    try:
        bindings = db.list_zone_bindings(camera_id=camera_id)
        zones = {z.id: z for z in db.list_zones()}
    except Exception as exc:  # noqa: BLE001 - 存储读失败不阻断 worker 启动
        logger.warning("读取区域绑定失败 camera=%s: %s", camera_id, exc)
        return {}
    wanted = set(rule_ids)
    out: dict[str, WatchZone] = {}
    for binding in bindings:
        if binding.rule_id not in wanted:
            continue
        zone = _enabled_binding_zone(db, binding, zones)
        if zone is not None:
            out[binding.rule_id] = zone
    return out


def zone_for_rule(db: Any, camera_id: str, rule_id: str) -> WatchZone | None:
    """查询某摄像头某规则当前生效区域（每次 schedule 评估刷新，热生效）；失败返回 None。"""
    if not has_zone_repository(db):
        return None
    try:
        bindings = db.list_zone_bindings(camera_id=camera_id, rule_id=rule_id)
        for binding in bindings:
            if not bool(binding.enabled):
                continue
            zone = db.get_zone(binding.zone_id)
            if zone is not None and zone.enabled:
                return zone
    except Exception as exc:  # noqa: BLE001
        logger.warning("查询规则区域失败 camera=%s rule=%s: %s", camera_id, rule_id, exc)
    return None


def _is_schedule(rule: Any) -> bool:
    mode = getattr(rule, "trigger_mode", "")
    return str(getattr(mode, "value", mode)) == "schedule"


def restore_rule_verdicts(db: Any, settings: Any, camera_id: str, runtimes: dict[str, Any]) -> None:
    """按 ``CAMWATCH_RULE_STATE_PERSIST`` 从 zone_states 恢复 schedule 规则最近判定。"""
    if not bool(getattr(settings, "rule_state_persist", False)) or not has_zone_repository(db):
        return
    for rule_id, rt in runtimes.items():
        if not _is_schedule(rt.rule):
            continue
        try:
            state = db.get_zone_state(camera_id, rule_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("恢复规则状态失败 camera=%s rule=%s: %s", camera_id, rule_id, exc)
            continue
        if state is not None and state.last_verdict is not None:
            rt.last_verdict = bool(state.last_verdict)


def persist_rule_verdict(
    db: Any, settings: Any, camera_id: str, rule_id: str, zone_id: str,
    verdict: bool, *, at: str = "",
) -> bool:
    """把 schedule 规则最近判定写入 zone_states（失败只告警，不影响判定与事件链）。"""
    if not bool(getattr(settings, "rule_state_persist", False)) or not has_zone_repository(db):
        return False
    state = ZoneState(
        camera_id=camera_id, rule_id=rule_id, zone_id=zone_id or "",
        last_verdict=bool(verdict), last_ts=at or now_iso(),
    )
    try:
        db.save_zone_state(state)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("规则状态持久化失败 camera=%s rule=%s: %s", camera_id, rule_id, exc)
        return False


def zone_health(db: Any) -> dict[str, Any]:
    """``/api/health`` 的 ``zones`` 段落：可选能力可用性与区域/绑定/状态计数。"""
    info: dict[str, Any] = {
        "available": False, "zones": 0, "bindings": 0, "states": 0, "error": "",
    }
    if not has_zone_repository(db):
        info["error"] = "当前存储后端未实现 ZoneRepository 可选能力"
        return info
    try:
        info["zones"] = len(db.list_zones())
        info["bindings"] = len(db.list_zone_bindings())
        info["states"] = len(db.list_zone_states())
        info["available"] = True
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"区域仓储读取失败: {exc}"
    return info


def cleanup_camera_zones(db: Any, camera_id: str) -> None:
    """摄像头删除时的区域绑定/状态级联清理（无仓储能力时跳过；失败只告警）。"""
    if not has_zone_repository(db):
        return
    try:
        for binding in db.list_zone_bindings(camera_id=camera_id):
            db.delete_zone_binding(binding.id)
        db.delete_zone_states_for_camera(camera_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理摄像头区域绑定失败 camera=%s: %s", camera_id, exc)


def cleanup_rule_zones(db: Any, rule_id: str) -> None:
    """规则删除时清理引用它的区域绑定与对应规则状态（失败只告警）。"""
    if not has_zone_repository(db):
        return
    try:
        for binding in db.list_zone_bindings(rule_id=rule_id):
            db.delete_zone_binding(binding.id)
        for state in db.list_zone_states():
            if state.rule_id == rule_id:
                db.delete_zone_state(state.camera_id, state.rule_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理规则区域绑定失败 rule=%s: %s", rule_id, exc)
