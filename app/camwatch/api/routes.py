"""REST 路由。

约定：
  - 所有写操作完成后调用 supervisor.sync()，让配置变更立刻反映到运行中的管道。
  - 返回体统一用 pydantic 模型（FastAPI 自动序列化），前端拿到的就是 models.py 里的字段名。
  - 删除空间/摄像头/规则后，运行中的 worker 会被 supervisor 一并清理。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..models import (
    Camera,
    CameraBase,
    EventRule,
    EventRuleBase,
    Incident,
    Space,
    SpaceBase,
)
from ..streaming.source import VideoStream, resolve_url
from ..timeutil import get_timezone_name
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
@router.get("/health")
def health() -> dict[str, Any]:
    st: AppState = get_state()
    comp = st.component_status()
    vlm_ok, vlm_error = _probe_vlm(st.settings, st.stub)
    return {
        "ok": True,
        "stub": st.stub,
        "version": "0.2.0",
        "timezone": get_timezone_name(),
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
    }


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
def _cleanup_evidence_files(items: list[Incident]) -> None:
    """删除已删事件对应的证据图；文件缺失不应影响事件删除本身。"""
    for item in items:
        if not item.frame_path:
            continue
        try:
            Path(item.frame_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("事件已删除，但证据图清理失败 %s: %s", item.frame_path, exc)


@router.get("/incidents", response_model=list[Incident])
def list_incidents(
    camera_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[Incident]:
    return get_state().db.list_incidents(camera_id=camera_id, limit=limit)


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


# 集合级端点（批量删除 / 清空）注册在 /incidents/{incident_id} 之前：
# 顺序无关紧要（方法/路径段数不同不会真正冲突），但集中放在一起更清晰。
@router.post("/incidents/batch-delete")
def batch_delete_incidents(payload: IncidentIdsIn) -> dict[str, Any]:
    """按 id 批量删除事件并清理各自证据图，返回实际删除条数。"""
    removed = get_state().db.delete_incidents(payload.ids)
    _cleanup_evidence_files(removed)
    return {"ok": True, "deleted": len(removed)}


@router.delete("/incidents")
def clear_incidents() -> dict[str, Any]:
    """清空全部事件并清理证据图，返回实际删除条数。"""
    removed = get_state().db.clear_incidents()
    _cleanup_evidence_files(removed)
    return {"ok": True, "deleted": len(removed)}


@router.delete("/incidents/{incident_id}")
def delete_incident(incident_id: str) -> dict[str, bool]:
    item = get_state().db.delete_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    # 证据图与事件一并清理；文件缺失不影响删除事件本身。
    _cleanup_evidence_files([item])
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


# --------------------------------------------------------------------------- faces (P1)
class FaceAddIn(BaseModel):
    """用 base64 传图，避免为了 multipart 再装 python-multipart。"""

    name: str = Field(min_length=1, max_length=32)
    image_b64: str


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
        "backend": type(st.face).__name__ if st.face is not None else None,
    }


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
    try:
        import base64
        import binascii

        raw = payload.image_b64.split(",", 1)[-1]   # 兼容 data:image/jpeg;base64, 前缀
        try:
            buf = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"图片 base64 解析失败: {exc}") from exc
        img = _decode_upload_image(buf)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"图片解码失败: {exc}") from exc
    if img is None:
        raise HTTPException(400, "不是有效图片")
    if not st.face.add_person(payload.name, img):
        raise HTTPException(400, "这张照片里没检出人脸，换一张正脸清晰的照片")
    return {"ok": True, "people": st.face.list_people() if hasattr(st.face, "list_people") else {}}


@router.post("/faces/reload")
def reload_faces() -> dict[str, Any]:
    st = get_state()
    if st.face is None or not hasattr(st.face, "reload_gallery"):
        raise HTTPException(400, "人脸比对未启用")
    counts = st.face.reload_gallery()
    return {"ok": True, "people": counts}


# --------------------------------------------------------------------------- status / sync
@router.get("/status")
def pipeline_status() -> list[dict[str, Any]]:
    st = get_state()
    return [s.model_dump() for s in st.supervisor.all_status()]


@router.post("/pipeline/sync")
def pipeline_sync() -> dict[str, Any]:
    st = get_state()
    states = st.supervisor.sync()
    return {"ok": True, "workers": states, "at": time.time()}
