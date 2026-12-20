"""REST 路由。

约定：
  - 所有写操作完成后调用 supervisor.sync()，让配置变更立刻反映到运行中的管道。
  - 返回体统一用 pydantic 模型（FastAPI 自动序列化），前端拿到的就是 models.py 里的字段名。
  - 删除空间/摄像头/规则后，运行中的 worker 会被 supervisor 一并清理。
"""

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

from ..db import DASHBOARD_MAX_CAMERAS
from ..discovery import (
    DEFAULT_PORTS as ONVIF_DEFAULT_PORTS,
    discover as onvif_discover,
    get_stream_uris as onvif_get_stream_uris,
)
from ..evaluation import (
    EVAL_EXPORT_COLUMNS,
    INCIDENT_EXPORT_COLUMNS,
    evaluation_export_row,
    incident_export_row,
    miss_report_export_row,
    summarize,
)
from ..models import (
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
from ..recording import resolve_clip_path
from ..rule_specs import DEFAULT_PROMPT, DEFAULT_VLM_SCHEMA, PRESET_RULES
from ..streaming.source import VideoStream, resolve_url
from ..timeutil import get_timezone_name, normalize_time_bound, now_local
from .deps import AppState, get_state

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- helpers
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


def _validate_camera_rules(rules: Any) -> None:
    """D12：创建/更新摄像头时校验 overrides，非法立即 400。"""
    from ..pipeline.supervisor import validate_overrides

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
    from ..models import NotificationPolicy

    try:
        NotificationPolicy.model_validate(policy)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"通知策略非法: {exc}") from exc


def _touch(model: Any) -> Any:
    from ..models import now_iso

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


# --------------------------------------------------------------------------- meta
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
        from ..health import HealthMonitor

        monitor = HealthMonitor(st.settings)
        st.health_monitor = monitor
    return monitor.evaluate(rows, info, info.get("storage"))


# --------------------------------------------------------------------------- spaces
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
    if not st.db.delete_space(space_id):
        raise HTTPException(404, "空间不存在")
    st.supervisor.sync()
    return {"ok": True}


# --------------------------------------------------------------------------- cameras
@router.get("/cameras", response_model=list[Camera])
def list_cameras() -> list[Camera]:
    return get_state().db.list_cameras()


@router.post("/cameras", response_model=Camera)
def create_camera(payload: CameraBase) -> Camera:
    st = get_state()
    _validate_camera_rules(payload.rules)
    if payload.space_id and st.db.get_space(payload.space_id) is None:
        raise HTTPException(400, "space_id 不存在")
    cam = Camera(**payload.model_dump())
    if cam.source_type == "mediamtx" and not cam.pull_url and cam.ingest_path:
        cam.pull_url = resolve_url(
            cam.pull_url, cam.source_type, st.settings.media_rtsp_base, cam.ingest_path
        )
    st.db.save_camera(cam)
    st.supervisor.sync()
    return cam


@router.put("/cameras/{camera_id}", response_model=Camera)
def update_camera(camera_id: str, payload: dict[str, Any]) -> Camera:
    st = get_state()
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    _validate_camera_rules(payload.get("rules"))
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
    st.db.save_camera(_touch(cam))
    st.supervisor.sync()   # 签名变化会重建 worker，实现热更新
    return cam


@router.delete("/cameras/{camera_id}")
def delete_camera(camera_id: str) -> dict[str, bool]:
    st = get_state()
    if not st.db.delete_camera(camera_id):
        raise HTTPException(404, "摄像头不存在")
    # 清掉该路遗留的冷却记录，避免重建同 id 摄像头/重启进程后恢复出幽灵冷却。
    st.db.delete_camera_cooldowns(camera_id)
    st.supervisor.sync()
    return {"ok": True}


class ProbeInfo(BaseModel):
    ok: bool
    message: str = ""
    resolved_url: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    elapsed_s: float = 0.0


@router.post("/cameras/{camera_id}/probe", response_model=ProbeInfo)
def probe_camera(camera_id: str) -> ProbeInfo:
    st = get_state()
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


# --------------------------------------------------------------------------- ONVIF 发现
class OnvifDiscoverRequest(BaseModel):
    network: str = ""
    ports: list[int] | None = None
    timeout_s: float | None = None
    concurrency: int | None = None


class OnvifStreamUriRequest(BaseModel):
    device: dict[str, Any]
    username: str
    password: str
    timeout_s: float | None = None


class OnvifStreamUriInfo(BaseModel):
    ok: bool
    streams: list[dict[str, Any]] = Field(default_factory=list)
    message: str = ""


def _parse_ports(raw: str) -> list[int]:
    """把 '80,8080' 解析成端口列表；非法项丢弃，全非法回退默认 80。"""
    ports: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            p = int(part)
            if 1 <= p <= 65535:
                ports.append(p)
        except ValueError:
            continue
    return ports or list(ONVIF_DEFAULT_PORTS)


def _existing_camera_ips(st: Any) -> set[str]:
    """从现有摄像头的 pull_url 里抽出 IP，用于给发现结果打「已添加」标记。"""
    import re
    from urllib.parse import urlparse

    ips: set[str] = set()
    for cam in st.db.list_cameras():
        url = (cam.pull_url or "").strip()
        if not url:
            continue
        host = ""
        try:
            host = urlparse(url).hostname or ""
        except Exception:  # noqa: BLE001
            pass
        if not host:
            m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", url)
            host = m.group(1) if m else ""
        if host:
            ips.add(host)
    return ips


def _stub_discover_devices() -> list[dict[str, Any]]:
    """演示模式的假发现结果，用于无摄像头环境下验证前端交互。"""
    return [
        {
            "ip": "192.168.50.154", "port": 80,
            "device_xaddr": "http://192.168.50.154/onvif/device_service",
            "media_xaddr": "http://192.168.50.154/onvif/media_service",
            "media2_xaddr": "http://192.168.50.154/onvif/media2_service",
            "services": [], "manufacturer": "Demo", "model": "IPC-Demo",
            "serial_number": "DEMO0001", "firmware_version": "1.0",
            "hardware_id": "", "suggested_name": "IPC-Demo (192.168.50.154)",
        }
    ]


@router.post("/onvif/discover")
def onvif_discover_route(payload: OnvifDiscoverRequest) -> dict[str, Any]:
    """匿名扫描网段内的 ONVIF 设备（不需要用户名密码）。

    返回所有发现到的设备，并给每个设备打上 already_added 标记——
    已添加的设备照样出现在列表里，只是前端把「添加」按钮置灰。
    """
    st = get_state()
    network = (payload.network or "").strip() or st.settings.onvif_network
    if st.stub:
        devices = _stub_discover_devices()
        existing = _existing_camera_ips(st)
        for d in devices:
            d["already_added"] = d["ip"] in existing
        return {"devices": devices, "scanned": 254, "elapsed_s": 0.3, "stub": True}
    if not network:
        raise HTTPException(400, "请填写要扫描的网段，如 192.168.50.0/24")
    ports = payload.ports or _parse_ports(st.settings.onvif_ports)
    timeout_s = payload.timeout_s if payload.timeout_s is not None else st.settings.onvif_timeout_s
    concurrency = payload.concurrency if payload.concurrency is not None else st.settings.onvif_concurrency
    try:
        result = onvif_discover(
            network,
            ports=ports,
            timeout_s=max(0.2, float(timeout_s)),
            concurrency=max(1, int(concurrency)),
            max_hosts=st.settings.onvif_max_hosts,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    existing = _existing_camera_ips(st)
    data = result.to_dict()
    for d in data["devices"]:
        d["already_added"] = d["ip"] in existing
    return data


@router.post("/onvif/stream-uri", response_model=OnvifStreamUriInfo)
def onvif_stream_uri_route(payload: OnvifStreamUriRequest) -> OnvifStreamUriInfo:
    """用用户名/密码鉴权，拿指定 ONVIF 设备的 RTSP 流地址。

    凭据只在本请求的入参里出现，不落库、不写日志、不进返回结果。
    """
    st = get_state()
    if st.stub:
        return OnvifStreamUriInfo(
            ok=True,
            streams=[
                {
                    "profile_token": "Profile_1", "profile_name": "mainStream",
                    "rtsp_url": "rtsp://admin:***@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
                },
                {
                    "profile_token": "Profile_2", "profile_name": "subStream",
                    "rtsp_url": "rtsp://admin:***@192.168.50.154:554/cam/realmonitor?channel=1&subtype=1",
                },
            ],
            message="演示模式：返回假流地址",
        )
    timeout_s = payload.timeout_s if payload.timeout_s is not None else max(3.0, st.settings.onvif_timeout_s)
    try:
        streams = onvif_get_stream_uris(
            payload.device, payload.username, payload.password, timeout_s=timeout_s
        )
    except PermissionError as exc:
        return OnvifStreamUriInfo(ok=False, message=str(exc))
    except ValueError as exc:
        return OnvifStreamUriInfo(ok=False, message=str(exc))
    except RuntimeError as exc:
        return OnvifStreamUriInfo(ok=False, message=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("ONVIF 获取流地址失败: %s", exc)
        return OnvifStreamUriInfo(ok=False, message=f"获取流地址失败: {exc}")
    return OnvifStreamUriInfo(
        ok=True,
        streams=[s.to_dict() for s in streams],
        message=f"获取到 {len(streams)} 个流地址",
    )


@router.get("/cameras/{camera_id}/snapshot")
def camera_snapshot(camera_id: str) -> Response:
    """实时监控取帧：返回该摄像头当前最新一帧的 JPEG。

    复用运行中 worker 的共享帧源（唯一 RTSP 连接发布的帧），前端按固定节拍
    轮询本接口拼出近似实时的画面，不额外建立拉流连接、不影响识别管道。
    走 /api 前缀，因此与其他接口一样受可选 Bearer 令牌保护。
    """
    st = get_state()
    if st.db.get_camera(camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    frame = st.supervisor.latest_frame(camera_id)
    if frame is None:
        # 摄像头未启动 / 流未连上 / 帧已过期：前端据此显示"等待画面"。
        raise HTTPException(503, "该摄像头当前没有实时画面（可能未启动或流未连接）")
    try:
        import cv2  # type: ignore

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
def start_camera(camera_id: str) -> dict[str, Any]:
    st = get_state()
    if not st.supervisor.start_camera(camera_id):
        raise HTTPException(400, "启动失败：摄像头不存在或没有可用规则")
    return {"ok": True, "status": st.supervisor.get_status(camera_id).model_dump()}


@router.post("/cameras/{camera_id}/stop")
def stop_camera(camera_id: str) -> dict[str, Any]:
    st = get_state()
    ok = st.supervisor.stop_camera(camera_id)
    return {"ok": ok}


@router.post("/cameras/{camera_id}/reset-cooldown")
def reset_camera_cooldowns(camera_id: str) -> dict[str, Any]:
    """立即清掉该摄像头下所有规则的冷却，不影响其他摄像头。"""
    st = get_state()
    if st.db.get_camera(camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    return {"ok": True, **st.supervisor.reset_camera_cooldowns(camera_id)}


@router.post("/cameras/{camera_id}/rules/{rule_id}/reset-cooldown")
def reset_cooldown(camera_id: str, rule_id: str) -> dict[str, Any]:
    """立即清掉某路管道指定事件的冷却，规则回到巡检。"""
    st = get_state()
    cam = st.db.get_camera(camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    if not any(r.rule_id == rule_id and r.enabled for r in cam.rules):
        raise HTTPException(400, "该规则未启用或未绑定到此摄像头")
    result = st.supervisor.reset_cooldown(camera_id, rule_id)
    return {"ok": True, **result}


# --------------------------------------------------------------------------- dashboard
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


# --------------------------------------------------------------------------- meta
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


# --------------------------------------------------------------------------- rules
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


# --------------------------------------------------------------------------- incidents
def _cleanup_evidence_files(items: list[Incident], clips_dir: str | None = None) -> None:
    """删除已删事件对应的证据图与录像片段；文件缺失不应影响事件删除本身。"""
    for item in items:
        if item.frame_path:
            try:
                Path(item.frame_path).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("事件已删除，但证据图清理失败 %s: %s", item.frame_path, exc)
        if item.clip_path and clips_dir:
            clip = resolve_clip_path(clips_dir, item.clip_path)
            if clip is not None:
                try:
                    clip.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("事件已删除，但录像片段清理失败 %s: %s", item.clip_path, exc)


@router.get("/incidents", response_model=list[Incident])
def list_incidents(
    camera_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[Incident]:
    return get_state().db.list_incidents(camera_id=camera_id, limit=limit)


# D3：检索 / 分页 / 导出。旧 /api/incidents 保留不动，避免破坏现有客户端与轮询。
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


def _check_optional_annotation_label(label: str | None) -> str | None:
    if not label:
        return None
    _check_annotation_label(label)
    return label


@router.get("/incidents/search")
def search_incidents(
    camera_id: str | None = None,
    space_id: str | None = None,
    incident_type: str | None = None,
    severity: str | None = None,
    annotation_label: str | None = None,
    review_status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort: str = Query(default="ts_desc"),
) -> dict[str, Any]:
    """事件检索：按时间/类型/级别/空间/标注/机器复核状态筛选并分页。"""
    if sort not in {"ts_desc", "ts_asc"}:
        raise HTTPException(400, "sort 仅支持 ts_desc / ts_asc")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    label = _check_optional_annotation_label(annotation_label)
    items, total = get_state().db.search_incidents(
        camera_id=camera_id or None,
        space_id=space_id or None,
        incident_type=incident_type or None,
        severity=severity or None,
        annotation_label=label,
        review_status=review_status or None,
        from_ts=from_ts,
        to_ts=to_ts,
        page=page,
        page_size=page_size,
        sort=sort,
    )
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/incidents/export.csv")
def export_incidents_csv(
    camera_id: str | None = None,
    space_id: str | None = None,
    incident_type: str | None = None,
    severity: str | None = None,
    annotation_label: str | None = None,
    review_status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    sort: str = Query(default="ts_desc"),
) -> Response:
    """按筛选条件导出事件 CSV（上限 5000 行；超出时响应头 X-Export-Truncated=1）。"""
    if sort not in {"ts_desc", "ts_asc"}:
        raise HTTPException(400, "sort 仅支持 ts_desc / ts_asc")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    label = _check_optional_annotation_label(annotation_label)
    limit = 5000
    items, total = get_state().db.search_incidents(
        camera_id=camera_id or None,
        space_id=space_id or None,
        incident_type=incident_type or None,
        severity=severity or None,
        annotation_label=label,
        review_status=review_status or None,
        from_ts=from_ts,
        to_ts=to_ts,
        page=1,
        page_size=limit,
        sort=sort,
    )
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM：Excel 直接打开中文不乱码
    writer = csv.DictWriter(
        buf, fieldnames=INCIDENT_EXPORT_COLUMNS, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for item in items:
        writer.writerow(incident_export_row(item))
    stamp = now_local().strftime("%Y%m%d-%H%M")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="camwatch-incidents-{stamp}.csv"',
            "X-Export-Total": str(total),
            "X-Export-Truncated": "1" if total > len(items) else "0",
        },
    )


class IncidentNoteIn(BaseModel):
    note: str = Field(default="", max_length=2000)


class IncidentIdsIn(BaseModel):
    """批量删除：客户端勾选的事件 id 列表（不存在的 id 会被忽略）。"""
    ids: list[str] = Field(default_factory=list)


@router.patch("/incidents/{incident_id}/note", response_model=Incident)
def update_incident_note(incident_id: str, payload: IncidentNoteIn) -> Incident:
    item = get_state().db.update_incident_note(incident_id, payload.note.strip())
    if item is None:
        raise HTTPException(404, "事件不存在")
    return item


# B 组：事件标注（状态 + 说明 + 处理人 + 时间线）。与 C2 的 review_status（机器复核）分离。
class IncidentAnnotationIn(BaseModel):
    label: str = Field(default="unreviewed", max_length=32)
    reason: str = Field(default="", max_length=2000)
    actor: str = Field(default="", max_length=64)


class IncidentBatchAnnotateIn(IncidentAnnotationIn):
    ids: list[str] = Field(default_factory=list)


def _check_annotation_label(label: str) -> None:
    valid = {e.value for e in AnnotationLabel}
    if label not in valid:
        raise HTTPException(400, f"未知标注状态: {label}（可选 {sorted(valid)}）")


@router.patch("/incidents/{incident_id}/annotation", response_model=Incident)
def update_incident_annotation(incident_id: str, payload: IncidentAnnotationIn) -> Incident:
    _check_annotation_label(payload.label)
    item = get_state().db.update_incident_annotation(
        incident_id, payload.label, payload.reason.strip(), payload.actor.strip()
    )
    if item is None:
        raise HTTPException(404, "事件不存在")
    return item


@router.get("/incidents/{incident_id}/annotations", response_model=list[AnnotationEvent])
def get_incident_annotations(incident_id: str) -> list[AnnotationEvent]:
    st = get_state()
    if st.db.get_incident(incident_id) is None:
        raise HTTPException(404, "事件不存在")
    return st.db.list_incident_annotations(incident_id)


@router.post("/incidents/batch-annotate")
def batch_annotate_incidents(payload: IncidentBatchAnnotateIn) -> dict[str, Any]:
    """批量标注（先勾选多条事件再统一设状态/说明/处理人）。"""
    _check_annotation_label(payload.label)
    updated = get_state().db.batch_annotate_incidents(
        payload.ids, payload.label, payload.reason.strip(), payload.actor.strip()
    )
    return {"ok": True, "updated": len(updated)}


# 集合级端点（批量删除 / 清空）注册在 /incidents/{incident_id} 之前：
# 顺序无关紧要（方法/路径段数不同不会真正冲突），但集中放在一起更清晰。
@router.post("/incidents/batch-delete")
def batch_delete_incidents(payload: IncidentIdsIn) -> dict[str, Any]:
    """按 id 批量删除事件并清理各自证据图/片段，返回实际删除条数。"""
    st = get_state()
    removed = st.db.delete_incidents(payload.ids)
    _cleanup_evidence_files(removed, st.settings.clips_dir)
    return {"ok": True, "deleted": len(removed)}


@router.delete("/incidents")
def clear_incidents() -> dict[str, Any]:
    """清空全部事件并清理证据图/片段，返回实际删除条数。"""
    st = get_state()
    removed = st.db.clear_incidents()
    _cleanup_evidence_files(removed, st.settings.clips_dir)
    return {"ok": True, "deleted": len(removed)}


@router.delete("/incidents/{incident_id}")
def delete_incident(incident_id: str) -> dict[str, bool]:
    st = get_state()
    item = st.db.delete_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    # 证据图与片段一并清理；文件缺失不影响删除事件本身。
    _cleanup_evidence_files([item], st.settings.clips_dir)
    return {"ok": True}


@router.get("/incidents/{incident_id}/frame")
def incident_frame(incident_id: str) -> FileResponse:
    st = get_state()
    item = st.db.get_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    path = Path(item.frame_path or "")
    if not item.frame_path or not path.exists():
        raise HTTPException(404, "该事件没有证据图")
    return FileResponse(path, media_type="image/jpeg")


def _parse_byte_range(header: str, size: int) -> tuple[int, int]:
    """解析单段 Range: bytes=start-end；非法抛 416（响应带 Content-Range: bytes */size）。"""
    def bad() -> HTTPException:
        return HTTPException(
            416, "Range 不满足", headers={"Content-Range": f"bytes */{size}"}
        )

    text = (header or "").strip()
    if not text.lower().startswith("bytes="):
        raise bad()
    spec = text.split("=", 1)[1].split(",", 1)[0].strip()
    if "-" not in spec:
        raise bad()
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:  # bytes=-N：最后 N 字节
            length = int(end_s)
            if length <= 0:
                raise bad()
            start = max(0, size - length)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        raise bad() from None
    if start < 0 or start >= size or end < start:
        raise bad()
    end = min(end, size - 1)
    return start, end


@router.get("/incidents/{incident_id}/clip")
def incident_clip(incident_id: str, request: Request) -> Response:
    """D2：回放事件触发录像片段（video/mp4）；支持单段 Range 以便前端拖动。"""
    st = get_state()
    item = st.db.get_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    if not item.clip_path:
        raise HTTPException(404, "该事件没有录像片段")
    path = resolve_clip_path(st.settings.clips_dir, item.clip_path)
    if path is None or not path.exists() or not path.is_file():
        raise HTTPException(404, "录像片段文件不存在（可能已被保留策略清理）")
    size = path.stat().st_size
    range_header = request.headers.get("range")
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if range_header:
        start, end = _parse_byte_range(range_header, size)
        with path.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read(end - start + 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(len(chunk))
        return Response(content=chunk, status_code=206, media_type="video/mp4", headers=headers)
    return FileResponse(path, media_type="video/mp4", headers=headers)


# --------------------------------------------------------------------------- faces (P1)
# 批量录入上限：一次请求里所有图片都是 base64 放在同一个 JSON 里，没有上限会
# 让几十张照片同步阻塞 HTTP 线程并占用大内存（实测家人库补库只需 3~5 张/人）。
MAX_FACE_UPLOAD_IMAGES = 10
MAX_FACE_UPLOAD_TOTAL_CHARS = 12_000_000  # base64 总字符数 ≈ 9MB 原始图片


class FaceAddIn(BaseModel):
    """用 base64 传图，避免为了 multipart 再装 python-multipart。

    兼容两种调用（可同时给，会合并去重）：
    - 单张（旧）：{"name": ..., "image_b64": "..."}
    - 多张（新）：{"name": ..., "images_b64": ["...", "..."]}
    """

    name: str = Field(min_length=1, max_length=32)
    image_b64: str | None = None
    images_b64: list[str] | None = None

    def all_images(self) -> list[str]:
        """单张/多张统一成一个列表，保持顺序并去重（image_b64 在前）。"""
        out: list[str] = []
        for one in [self.image_b64, *(self.images_b64 or [])]:
            if one and one not in out:
                out.append(one)
        return out


@router.get("/faces")
def list_faces() -> dict[str, Any]:
    st = get_state()
    people: dict[str, int] = {}
    if st.face is not None and hasattr(st.face, "list_people"):
        try:
            people = st.face.list_people()
        except Exception:  # noqa: BLE001
            people = {}
    if not people:
        from ..vision.face import list_known_people

        people = list_known_people(st.settings.face_dir)
    err = st.component_errors.get("face", "")
    fallback = st.face is None and not st.stub
    return {
        "enabled": st.face is not None,
        # D3：模型真正可用 / 已回退到纯 VLM，界面要给出醒目提示
        "model_ready": st.face is not None and not st.stub,
        "fallback": fallback,
        "error": err,
        "message": (
            f"人脸比对不可用（{err}），陌生人规则已退回纯 VLM 判断"
            if fallback and err
            else "未启用人脸比对（CAMWATCH_FACE_ENABLED=0），陌生人规则已退回纯 VLM 判断"
            if fallback
            else ""
        ),
        "dir": st.settings.face_dir,
        "threshold": st.settings.face_threshold,
        "people": people,
        "photos": list_face_photos(st.settings.face_dir),
        "backend": type(st.face).__name__ if st.face is not None else None,
    }


_IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def list_face_photos(face_dir: str) -> dict[str, list[dict[str, str]]]:
    """列出每个人名下已录入照片：文件名 + 上传时间（文件写入时刻）。

    供界面查看已录照片、避免重复上传。时间取文件 mtime（cv2.imwrite 上传时写入），
    按本地时区格式化；读取失败留空串不影响展示。
    """
    from datetime import datetime

    root = Path(face_dir)
    out: dict[str, list[dict[str, str]]] = {}
    if not root.exists():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        files: list[dict[str, str]] = []
        for f in sorted(d.iterdir()):
            if not (f.is_file() and f.suffix.lower() in _IMG_EXT):
                continue
            try:
                ts = datetime.fromtimestamp(f.stat().st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
            except Exception:  # noqa: BLE001
                ts = ""
            files.append({"file": f.name, "ts": ts})
        if files:
            out[d.name] = files
    return out


def _face_photo_path(face_dir: str, name: str, filename: str) -> Path:
    """解析单张家人照片路径并做目录穿越校验，失败抛 400/404。"""
    root = Path(face_dir).resolve()
    # name 必须是单层目录名（禁止 /、..、绝对路径），filename 必须是纯文件名
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or Path(name).name != name
    ):
        raise HTTPException(400, "非法姓名")
    if (
        not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or Path(filename).name != filename
        or Path(filename).suffix.lower() not in _IMG_EXT
    ):
        raise HTTPException(400, "非法文件名")
    path = (root / name / filename).resolve()
    if root not in path.parents:  # 解析后必须仍在家人库根目录内
        raise HTTPException(400, "非法路径")
    if not path.is_file():
        raise HTTPException(404, "照片不存在")
    return path


@router.get("/faces/photo/{name}/{filename}")
def face_photo(name: str, filename: str) -> FileResponse:
    st = get_state()
    path = _face_photo_path(st.settings.face_dir, name, filename)
    media = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".bmp": "image/bmp", ".webp": "image/webp"}
    return FileResponse(path, media_type=media.get(path.suffix.lower(), "image/jpeg"))


@router.delete("/faces/photo/{name}/{filename}")
def delete_face_photo(name: str, filename: str) -> dict[str, Any]:
    st = get_state()
    path = _face_photo_path(st.settings.face_dir, name, filename)
    path.unlink()
    # 删除后重建索引，让内存里的向量库立刻反映磁盘变化
    people: dict[str, int] = {}
    if st.face is not None and hasattr(st.face, "reload_gallery"):
        try:
            people = st.face.reload_gallery()
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除照片后重建家人库失败: %s", exc)
    if not people:
        from ..vision.face import list_known_people
        people = list_known_people(st.settings.face_dir)
    return {"ok": True, "people": people, "photos": list_face_photos(st.settings.face_dir)}


@router.post("/faces")
def add_face(payload: FaceAddIn) -> dict[str, Any]:
    st = get_state()
    if st.stub:
        raise HTTPException(400, "演示模式不支持录入家人，请切换到真实模式后重试")
    if st.face is None:
        err = st.component_errors.get("face", "")
        if err:
            raise HTTPException(
                400,
                f"人脸比对组件不可用（{err}），请安装 insightface/onnxruntime 后重启应用",
            )
        raise HTTPException(400, "未启用人脸比对（CAMWATCH_FACE_ENABLED=0），无法录入家人")

    images = payload.all_images()
    if not images:
        raise HTTPException(400, "未提供图片：请传 image_b64（单张）或 images_b64（多张）")
    if len(images) > MAX_FACE_UPLOAD_IMAGES:
        raise HTTPException(
            400, f"一次最多上传 {MAX_FACE_UPLOAD_IMAGES} 张，请分批提交（本次 {len(images)} 张）"
        )
    total_chars = sum(len(one) for one in images)
    if total_chars > MAX_FACE_UPLOAD_TOTAL_CHARS:
        raise HTTPException(
            400,
            f"图片总大小超限（base64 约 {total_chars / 1_000_000:.1f}M 字符 > "
            f"{MAX_FACE_UPLOAD_TOTAL_CHARS / 1_000_000:.1f}M），请压缩后分批上传",
        )

    import base64
    import binascii

    # 逐张解码/录入，单张失败不影响其余；全部失败才沿用旧的 400 语义。
    added = 0
    failed: list[dict[str, Any]] = []
    for idx, one in enumerate(images):
        reason: str | None = None
        try:
            raw = one.split(",", 1)[-1]   # 兼容 data:image/jpeg;base64, 前缀
            buf = base64.b64decode(raw, validate=False)
            img = _decode_upload_image(buf)
            if img is None:
                reason = "不是有效图片"
            elif not st.face.add_person(payload.name, img):
                reason = "这张照片里没检出人脸，换一张正脸清晰的照片"
        except (binascii.Error, ValueError) as exc:
            reason = f"图片 base64 解析失败: {exc}"
        except Exception as exc:  # noqa: BLE001
            reason = f"图片解码失败: {exc}"
        if reason is None:
            added += 1
        else:
            failed.append({"index": idx, "reason": reason})

    if added == 0:
        first = failed[0]["reason"] if failed else "录入失败"
        raise HTTPException(
            400,
            first if len(failed) <= 1 else f"全部 {len(failed)} 张录入失败：{first}",
        )

    return {
        "ok": True,
        "added": added,
        "total": len(images),
        "failed": failed,
        "people": st.face.list_people() if hasattr(st.face, "list_people") else {},
    }


@router.post("/faces/reload")
def reload_faces() -> dict[str, Any]:
    st = get_state()
    if st.face is None or not hasattr(st.face, "reload_gallery"):
        raise HTTPException(400, "人脸比对未启用")
    counts = st.face.reload_gallery()
    return {"ok": True, "people": counts}


class FaceRenameIn(BaseModel):
    old_name: str = Field(min_length=1, max_length=32)
    new_name: str = Field(min_length=1, max_length=32)


@router.put("/faces/rename")
def rename_face(payload: FaceRenameIn) -> dict[str, Any]:
    """给家人改名：磁盘目录 + 内存索引一起改（向量与姓名无关，无需重算）。"""
    st = get_state()
    if st.stub:
        raise HTTPException(400, "演示模式不支持修改家人库，请切换到真实模式后重试")
    if st.face is None or not hasattr(st.face, "rename_person"):
        raise HTTPException(400, "人脸比对未启用或不支持改名")
    try:
        people = st.face.rename_person(payload.old_name, payload.new_name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "people": people,
        "photos": list_face_photos(st.settings.face_dir),
    }


@router.delete("/faces/person/{name}")
def delete_face_person(name: str) -> dict[str, Any]:
    """按人删除：删掉某位家人的全部照片及其人脸索引。"""
    st = get_state()
    if st.stub:
        raise HTTPException(400, "演示模式不支持修改家人库，请切换到真实模式后重试")
    if st.face is None or not hasattr(st.face, "delete_person"):
        raise HTTPException(400, "人脸比对未启用或不支持删除家人")
    try:
        deleted = st.face.list_people().get(name, 0) if hasattr(st.face, "list_people") else 0
        people = st.face.delete_person(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "deleted": deleted,
        "people": people,
        "photos": list_face_photos(st.settings.face_dir),
    }


# --------------------------------------------------------------------------- status / sync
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


# --------------------------------------------------------------------------- evaluation (H)
class MissReportIn(BaseModel):
    camera_id: str
    rule_id: str = Field(default="", max_length=64)
    start_ts: str
    end_ts: str
    kind: str = Field(default=MissReportKind.MISSED.value, max_length=32)
    reason: str = Field(default="", max_length=1000)
    created_by: str = Field(default="", max_length=64)


def _miss_report_kinds() -> set[str]:
    return {e.value for e in MissReportKind}


@router.post("/evaluation/miss-reports", response_model=MissReport)
def create_miss_report(payload: MissReportIn) -> MissReport:
    """标记漏报 / 负样本区间：框选"这段时间发生了 X 但系统没报"。"""
    st = get_state()
    if st.db.get_camera(payload.camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    if payload.kind not in _miss_report_kinds():
        raise HTTPException(
            400, f"未知区间类型: {payload.kind}（可选 {sorted(_miss_report_kinds())}）"
        )
    rule_id = payload.rule_id.strip()
    if rule_id and st.db.get_rule(rule_id) is None:
        raise HTTPException(400, f"规则不存在: {rule_id}")
    start_ts = _time_bound(payload.start_ts)
    end_ts = _time_bound(payload.end_ts, end_of_day=True)
    if not start_ts or not end_ts:
        raise HTTPException(400, "开始/结束时间不能为空")
    try:
        if datetime.fromisoformat(end_ts) <= datetime.fromisoformat(start_ts):
            raise HTTPException(400, "结束时间必须晚于开始时间")
    except ValueError as exc:
        raise HTTPException(400, f"时间格式不合法: {exc}") from exc
    report = MissReport(
        camera_id=payload.camera_id,
        rule_id=rule_id,
        start_ts=start_ts,
        end_ts=end_ts,
        kind=payload.kind,
        reason=payload.reason.strip(),
        created_by=payload.created_by.strip(),
    )
    return st.db.add_miss_report(report)


@router.get("/evaluation/miss-reports", response_model=list[MissReport])
def list_miss_reports(
    camera_id: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
) -> list[MissReport]:
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    return get_state().db.list_miss_reports(
        from_ts=from_ts or None, to_ts=to_ts or None, camera_id=camera_id or None
    )


@router.delete("/evaluation/miss-reports/{report_id}")
def delete_miss_report(report_id: str) -> dict[str, bool]:
    if not get_state().db.delete_miss_report(report_id):
        raise HTTPException(404, "漏报记录不存在")
    return {"ok": True}


@router.get("/evaluation/summary")
def evaluation_summary(
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    group_by: str = Query(default="camera"),
) -> dict[str, Any]:
    """分层评估指标：确认/误报/漏报、召回、延迟分位、进程运行态快照。"""
    if group_by not in {"camera", "rule"}:
        raise HTTPException(400, "group_by 仅支持 camera / rule")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    st = get_state()
    incidents, _ = st.db.search_incidents(
        from_ts=from_ts or None,
        to_ts=to_ts or None,
        page=1,
        page_size=1_000_000,
        sort="ts_desc",
    )
    misses = st.db.list_miss_reports(from_ts=from_ts or None, to_ts=to_ts or None)
    statuses: list[dict[str, Any]] = []
    try:
        statuses = [s.model_dump() for s in st.supervisor.all_status()]
    except Exception as exc:  # noqa: BLE001 - 运行态快照失败不影响历史指标
        logger.warning("评估汇总读取运行态失败: %s", exc)
    queue = st.vlm_executor.stats() if st.vlm_executor is not None else None
    return summarize(
        incidents,
        misses,
        group_by=group_by,
        from_ts=from_ts,
        to_ts=to_ts,
        statuses=statuses,
        queue=queue,
    )


@router.get("/evaluation/export")
def evaluation_export(
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    format: str = Query(default="csv"),
) -> Response:
    """导出评估集：事件（含标注/arm_mode/分层指标/clip 路径）+ 漏报报告；支持 csv/jsonl。"""
    fmt = (format or "").strip().lower()
    if fmt not in {"csv", "jsonl"}:
        raise HTTPException(400, "format 仅支持 csv / jsonl")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    st = get_state()
    limit = 5000
    incidents, total = st.db.search_incidents(
        from_ts=from_ts or None,
        to_ts=to_ts or None,
        page=1,
        page_size=limit,
        sort="ts_desc",
    )
    misses = st.db.list_miss_reports(from_ts=from_ts or None, to_ts=to_ts or None)
    stamp = now_local().strftime("%Y%m%d-%H%M")
    headers = {
        "Content-Disposition": f'attachment; filename="camwatch-eval-{stamp}.{fmt}"',
        "X-Export-Total": str(total + len(misses)),
        "X-Export-Truncated": "1" if total > len(incidents) else "0",
    }
    if fmt == "jsonl":
        lines: list[str] = []
        for inc in incidents:
            payload = {"record_type": "incident", **inc.model_dump(mode="json")}
            lines.append(json.dumps(payload, ensure_ascii=False, default=str))
        for report in misses:
            payload = {"record_type": "miss_report", **report.model_dump(mode="json")}
            lines.append(json.dumps(payload, ensure_ascii=False, default=str))
        return Response(
            content="\n".join(lines) + ("\n" if lines else ""),
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(
        buf, fieldnames=EVAL_EXPORT_COLUMNS, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for inc in incidents:
        writer.writerow(evaluation_export_row(inc))
    for report in misses:
        writer.writerow(miss_report_export_row(report))
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)
