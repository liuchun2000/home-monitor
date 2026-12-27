"""路由域：camera_control（多品牌云台控制驱动的统一 API）。

按摄像头解析已加载的 ``camwatch.camera_control`` 驱动，供实时监控页面调用；
驱动异常统一收敛为 502，凭据不出现在响应或日志里。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...camera_control import CameraControlContext, LoadedControlDriver
from ...models import Camera
from ..state import StateDep

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


class MoveRequest(BaseModel):
    pan: float = Field(ge=-1.0, le=1.0)
    tilt: float = Field(ge=-1.0, le=1.0)
    duration_s: float = Field(default=0.0, ge=0.0, le=3.0)


class PresetRequest(BaseModel):
    action: str = "list"
    token: str = ""


def _safe_error(exc: Exception, ctx: CameraControlContext) -> str:
    """收敛驱动异常文案，避免把拉流凭据或 SOAP 原文带回前端。"""
    text = str(exc)
    if ctx.password:
        text = text.replace(ctx.password, "***")
    return text[:180] if text else type(exc).__name__


def _resolve(
    st: Any, camera_id: str
) -> tuple[Camera, LoadedControlDriver, CameraControlContext]:
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    registry = getattr(st, "camera_control", None)
    if registry is None:
        raise HTTPException(501, "摄像头控制扩展点未初始化")
    ctx = CameraControlContext.from_camera(cam)
    found = registry.resolve(ctx)
    if found is None:
        raise HTTPException(501, "未找到适配该摄像头的品牌/型号控制驱动")
    return cam, found[0], ctx


def _call(action: str, fn: Any, ctx: CameraControlContext) -> dict[str, Any]:
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - 驱动故障按网关错误返回，不影响其它摄像头
        detail = _safe_error(exc, ctx)
        logger.warning("摄像头 %s 控制失败(%s): %s", ctx.camera_id, action, detail)
        raise HTTPException(502, f"云台控制失败: {detail}") from exc
    return result if isinstance(result, dict) else {"ok": True, "result": result}


@router.get("/camera-control/drivers")
def list_control_drivers(st: StateDep) -> dict[str, Any]:
    """已加载的全部品牌/型号控制驱动（并发共存，按摄像头分别匹配）。"""
    registry = getattr(st, "camera_control", None)
    return registry.describe() if registry is not None else {"drivers": [], "errors": {}}


@router.get("/camera-control/cameras/{camera_id}")
def camera_control_info(camera_id: str, st: StateDep) -> dict[str, Any]:
    """返回该摄像头匹配到的控制驱动、能力与当前状态（无驱动时正常返回 available=false）。"""
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    # 打开实时监控时若尚未缓存设备信息，做一次有界探测并入库，确保按型号精确匹配；
    # 设备不可达时静默跳过，仍可由驱动按 RTSP 等特征兜底识别。
    if cam.onvif_info is None and not st.stub:
        from ...discovery import fetch_device_info_for_camera
        from ...models import OnvifDeviceInfo, now_iso

        found_info = fetch_device_info_for_camera(cam, timeout_s=1.5)
        if found_info is not None:
            raw, xaddr = found_info
            cam.onvif_info = OnvifDeviceInfo(**raw, xaddr=xaddr, fetched_at=now_iso())
            st.db.save_camera(cam)
    registry = getattr(st, "camera_control", None)
    ctx = CameraControlContext.from_camera(cam)
    found = registry.resolve(ctx) if registry is not None else None
    if found is None:
        return {
            "camera_id": camera_id,
            "camera_name": cam.name,
            "available": False,
            "driver": None,
            "capabilities": {},
            "status": {},
            "reason": "未找到适配该摄像头的品牌/型号控制驱动（请先安装对应插件并确认设备信息/拉流地址）",
        }
    item, score = found
    caps = dict(item.as_dict().get("capabilities") or {})
    status: dict[str, Any] = {}
    if caps.get("status", True):
        try:
            raw = item.instance.status(ctx)
            status = raw if isinstance(raw, dict) else {}
        except Exception as exc:  # noqa: BLE001 - 状态查询失败不影响控制条渲染
            status = {"error": _safe_error(exc, ctx)}
    return {
        "camera_id": camera_id,
        "camera_name": cam.name,
        "available": True,
        "driver": item.as_dict(),
        "score": score,
        "capabilities": caps,
        "status": status,
    }


@router.post("/camera-control/cameras/{camera_id}/move")
def camera_control_move(camera_id: str, payload: MoveRequest, st: StateDep) -> dict[str, Any]:
    """下发归一化 pan/tilt 移动；duration_s=0 为持续移动，需再调用 stop。"""
    _cam, item, ctx = _resolve(st, camera_id)
    if not (item.as_dict().get("capabilities") or {}).get("pan_tilt", True):
        raise HTTPException(501, f"驱动 {item.entry_name} 不支持云台移动")
    return _call("move", lambda: item.instance.move(ctx, payload.pan, payload.tilt, duration_s=payload.duration_s), ctx)  # type: ignore[union-attr]


@router.post("/camera-control/cameras/{camera_id}/stop")
def camera_control_stop(camera_id: str, st: StateDep) -> dict[str, Any]:
    """停止当前云台动作。"""
    _cam, item, ctx = _resolve(st, camera_id)
    return _call("stop", lambda: item.instance.stop(ctx), ctx)  # type: ignore[union-attr]


@router.post("/camera-control/cameras/{camera_id}/presets")
def camera_control_presets(camera_id: str, payload: PresetRequest, st: StateDep) -> dict[str, Any]:
    """列出预置点或跳转到指定预置点（取决于驱动声明的 presets 能力）。"""
    _cam, item, ctx = _resolve(st, camera_id)
    caps = item.as_dict().get("capabilities") or {}
    action = (payload.action or "list").strip().lower()
    if action == "goto":
        if not caps.get("presets") or not callable(getattr(item.instance, "preset", None)):
            raise HTTPException(501, f"驱动 {item.entry_name} 不支持预置点跳转")
        token = payload.token.strip()
        if not token:
            raise HTTPException(400, "预置点 token 不能为空")
        return _call("preset", lambda: item.instance.preset(ctx, token), ctx)  # type: ignore[union-attr]
    if action == "list" and callable(getattr(item.instance, "presets", None)):
        return _call("presets", lambda: item.instance.presets(ctx), ctx)  # type: ignore[union-attr]
    raise HTTPException(400, "action 必须是 list 或 goto")


@router.post("/camera-control/cameras/{camera_id}/home")
def camera_control_home(camera_id: str, st: StateDep) -> dict[str, Any]:
    """归位（仅驱动声明 home 能力时可用）。"""
    _cam, item, ctx = _resolve(st, camera_id)
    if not (item.as_dict().get("capabilities") or {}).get("home") or not callable(
        getattr(item.instance, "home", None)
    ):
        raise HTTPException(501, f"驱动 {item.entry_name} 不支持归位")
    return _call("home", lambda: item.instance.home(ctx), ctx)  # type: ignore[union-attr]
