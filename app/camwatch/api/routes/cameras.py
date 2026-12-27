"""路由域：cameras（摄像头 CRUD、取帧、启停、冷却重置与级联清理）。"""
from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from ...models import Camera, CameraBase, OnvifDeviceInfo, now_iso
from ...streaming.source import VideoStream, resolve_url
from ..state import StateDep
from ._common import _merge, _touch
from .incidents import _cleanup_evidence_files

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _validate_camera_rules(rules: Any) -> None:
    """D12：创建/更新摄像头时校验 overrides，非法立即 400。"""
    from ...pipeline.supervisor import validate_overrides

    if not isinstance(rules, list):
        return
    for item in rules:
        overrides = item.get("overrides") if isinstance(item, dict) else getattr(item, "overrides", None)
        try:
            validate_overrides(overrides)
        except ValueError as exc:
            raise HTTPException(400, f"规则 overrides 非法: {exc}") from exc



def _validate_notify_policy(policy: Any) -> None:
    """A 组：校验摄像头级通知策略，非法返回 400（而非模型构造时 500）。"""
    if policy is None:
        return
    from ...models import NotificationPolicy

    try:
        NotificationPolicy.model_validate(policy)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"通知策略非法: {exc}") from exc



class ProbeInfo(BaseModel):
    ok: bool
    message: str = ""
    resolved_url: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    elapsed_s: float = 0.0



@router.get("/cameras", response_model=list[Camera])
def list_cameras(st: StateDep) -> list[Camera]:
    return st.db.list_cameras()



def _validate_component_overrides(overrides: Any) -> None:
    """1.5：校验摄像头级组件覆盖（未知 kind/实现直接 400）。"""
    from ...overrides import validate_camera_overrides

    try:
        validate_camera_overrides(overrides)
    except ValueError as exc:
        raise HTTPException(400, f"组件覆盖非法: {exc}") from exc


def _enrich_onvif_info_async(cam: Camera, st: Any) -> None:
    """保存摄像头后后台尽力读取 ONVIF 设备信息并入库（供品牌/型号控制驱动精确匹配）。

    不阻塞摄像头保存与管道 sync；设备不可达、无凭据或非 ONVIF 时静默跳过，
    用户仍可在摄像头管理页手动点「设备信息」重新获取。
    """
    if st.stub or not cam.pull_url or cam.onvif_info:
        return

    def _run() -> None:
        from ...discovery import fetch_device_info_for_camera

        found = fetch_device_info_for_camera(cam, timeout_s=2.0)
        if found is None:
            return
        raw, xaddr = found
        fresh = st.db.get_camera(cam.id)
        if fresh is not None and fresh.onvif_info is None:
            fresh.onvif_info = OnvifDeviceInfo(**raw, xaddr=xaddr, fetched_at=now_iso())
            st.db.save_camera(fresh)
            logger.info(
                "已自动获取摄像头 %s 的设备信息: %s %s",
                cam.id, raw.get("manufacturer", ""), raw.get("model", ""),
            )

    threading.Thread(target=_run, name=f"onvif-info-{cam.id}", daemon=True).start()


@router.post("/cameras", response_model=Camera)
def create_camera(payload: CameraBase, st: StateDep) -> Camera:
    _validate_camera_rules(payload.rules)
    _validate_component_overrides(payload.component_overrides)
    if payload.space_id and st.db.get_space(payload.space_id) is None:
        raise HTTPException(400, "space_id 不存在")
    cam = Camera(**payload.model_dump())
    if cam.source_type == "mediamtx" and not cam.pull_url and cam.ingest_path:
        cam.pull_url = resolve_url(
            cam.pull_url, cam.source_type, st.settings.media_rtsp_base, cam.ingest_path
        )
    st.db.save_camera(cam)
    _enrich_onvif_info_async(cam, st)
    st.supervisor.sync()
    return cam



@router.put("/cameras/{camera_id}", response_model=Camera)
def update_camera(camera_id: str, payload: dict[str, Any], st: StateDep) -> Camera:
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    _validate_camera_rules(payload.get("rules"))
    if "component_overrides" in payload:
        _validate_component_overrides(payload.get("component_overrides"))
    if "notify_policy" in payload:
        _validate_notify_policy(payload.get("notify_policy"))
    if "space_id" in payload and payload["space_id"] and st.db.get_space(payload["space_id"]) is None:
        raise HTTPException(400, "space_id 不存在")
    cam = Camera(**_merge(cam, payload))
    # 与 create_camera 对称：mediamtx 未填拉流地址时按 ingest_path 自动解析
    if cam.source_type == "mediamtx" and not cam.pull_url and cam.ingest_path:
        cam.pull_url = resolve_url(
            cam.pull_url, cam.source_type, st.settings.media_rtsp_base, cam.ingest_path
        )
    cam = _touch(cam)
    st.db.save_camera(cam)
    _enrich_onvif_info_async(cam, st)
    st.supervisor.sync()   # 签名变化会重建 worker，实现热更新
    return cam



def _remove_camera_tree(base: str, camera_id: str) -> None:
    """删除 base/<camera_id> 目录（clips 残留 / 证据图），严格限制在 base 内。"""
    if not base or not camera_id:
        return
    try:
        root = Path(base).resolve()
        target = (root / camera_id).resolve()
        if target.parent != root or not target.is_dir():
            return
        shutil.rmtree(target, ignore_errors=True)
    except OSError as exc:
        logger.warning("删除摄像头 %s 的目录 %s/%s 失败: %s", camera_id, base, camera_id, exc)


@router.delete("/cameras/{camera_id}")
def delete_camera(camera_id: str, st: StateDep) -> dict[str, bool]:
    """删除摄像头并级联清理其事件、标注、证据图、片段与冷却，避免隐私残留和存储泄漏。"""
    if st.db.get_camera(camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    # 先停 worker，避免删除过程中仍有事件/录像落库或写文件。
    st.supervisor.stop_camera(camera_id)
    removed = st.db.delete_camera_incidents(camera_id)
    st.db.delete_camera(camera_id)
    # 清掉该路遗留的冷却记录，避免重建同 id 摄像头/重启进程后恢复出幽灵冷却。
    st.db.delete_camera_cooldowns(camera_id)
    # 清掉该路的区域绑定与持久化规则状态（无 ZoneRepository 能力时自动跳过）。
    from ...zones import cleanup_camera_zones

    cleanup_camera_zones(st.db, camera_id)
    _cleanup_evidence_files(removed, st.settings.clips_dir)
    # 目录里可能还有未绑定事件的临时片段 capture_*.mp4 与残留证据图，整目录清理。
    _remove_camera_tree(st.settings.clips_dir, camera_id)
    _remove_camera_tree(st.settings.evidence_dir, camera_id)
    st.supervisor.sync()
    return {"ok": True}



@router.post("/cameras/{camera_id}/probe", response_model=ProbeInfo)
def probe_camera(camera_id: str, st: StateDep) -> ProbeInfo:
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    url = resolve_url(cam.pull_url, cam.source_type, st.settings.media_rtsp_base, cam.ingest_path)
    if st.stub:
        return ProbeInfo(
            ok=True, message="演示模式：跳过真实拉流", resolved_url=str(url), width=640, height=360, fps=25.0
        )
    probe = VideoStream.probe(url)
    return ProbeInfo(
        ok=probe.ok,
        message=probe.message,
        resolved_url=str(url),
        width=probe.width,
        height=probe.height,
        fps=probe.fps,
        elapsed_s=probe.elapsed_s,
    )



@router.get("/cameras/{camera_id}/snapshot")
def camera_snapshot(camera_id: str, st: StateDep) -> Response:
    """实时监控取帧：返回该摄像头当前最新一帧的 JPEG。

    复用运行中 worker 的共享帧源（唯一 RTSP 连接发布的帧），前端按固定节拍
    轮询本接口拼出近似实时的画面，不额外建立拉流连接、不影响识别管道。
    走 /api 前缀，因此与其他接口一样受可选 Bearer 令牌保护。
    """
    if st.db.get_camera(camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    frame = st.supervisor.latest_frame(camera_id)
    if frame is None:
        # 摄像头未启动 / 流未连上 / 帧已过期：前端据此显示"等待画面"。
        raise HTTPException(503, "该摄像头当前没有实时画面（可能未启动或流未连接）")
    try:
        import cv2

        quality = max(1, min(100, int(getattr(st.settings, "jpeg_quality", 80))))
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
        if not ok:
            raise RuntimeError("JPEG 编码失败")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"实时帧编码失败: {exc}") from exc
    return Response(
        content=buf.tobytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )



@router.post("/cameras/{camera_id}/start")
def start_camera(camera_id: str, st: StateDep) -> dict[str, Any]:
    if not st.supervisor.start_camera(camera_id):
        raise HTTPException(400, "启动失败：摄像头不存在或没有可用规则")
    status = st.supervisor.get_status(camera_id)
    if status is None:
        raise HTTPException(500, "摄像头已启动但无法读取状态")
    return {"ok": True, "status": status.model_dump()}



@router.post("/cameras/{camera_id}/stop")
def stop_camera(camera_id: str, st: StateDep) -> dict[str, Any]:
    ok = st.supervisor.stop_camera(camera_id)
    return {"ok": ok}



@router.post("/cameras/{camera_id}/reset-cooldown")
def reset_camera_cooldowns(camera_id: str, st: StateDep) -> dict[str, Any]:
    """立即清掉该摄像头下所有规则的冷却，不影响其他摄像头。"""
    if st.db.get_camera(camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    return {"ok": True, **st.supervisor.reset_camera_cooldowns(camera_id)}



@router.post("/cameras/{camera_id}/rules/{rule_id}/reset-cooldown")
def reset_cooldown(camera_id: str, rule_id: str, st: StateDep) -> dict[str, Any]:
    """立即清掉某路管道指定事件的冷却，规则回到巡检。"""
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    if not any(r.rule_id == rule_id and r.enabled for r in cam.rules):
        raise HTTPException(400, "该规则未启用或未绑定到此摄像头")
    result = st.supervisor.reset_cooldown(camera_id, rule_id)
    return {"ok": True, **result}

