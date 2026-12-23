"""路由域：discovery（ONVIF 发现与流地址探测）。"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...discovery import DEFAULT_PORTS as ONVIF_DEFAULT_PORTS
from ...discovery import discover as onvif_discover
from ...discovery import get_device_info as onvif_get_device_info
from ...discovery import get_stream_uris as onvif_get_stream_uris
from ...discovery import onvif_targets_from_pull_url
from ...models import Camera, OnvifDeviceInfo, now_iso
from ..deps import get_state

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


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



def _existing_cameras_by_ip(st: Any) -> dict[str, Camera]:
    """从现有摄像头的 pull_url 里抽出 IP → Camera，用于发现结果打标与回填已缓存的设备信息。"""
    import re
    from urllib.parse import urlparse

    by_ip: dict[str, Camera] = {}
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
            by_ip[host] = cam
    return by_ip


def _enrich_existing_device(device: dict[str, Any], cam: Camera | None) -> None:
    """给已添加设备的发现结果补上缓存的 ONVIF 设备信息（不改动匿名发现逻辑）。"""
    device["already_added"] = cam is not None
    if cam is None:
        return
    device["camera_name"] = cam.name
    info = cam.onvif_info
    if info is None:
        return
    for key in ("manufacturer", "model", "serial_number", "firmware_version", "hardware_id"):
        val = getattr(info, key, "")
        if val:
            device[key] = val
    device["device_info_fetched_at"] = info.fetched_at
    device["device_info_xaddr"] = info.xaddr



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



class OnvifDeviceInfoRequest(BaseModel):
    camera_id: str
    timeout_s: float | None = None


class OnvifDeviceInfoResponse(BaseModel):
    ok: bool
    info: dict[str, Any] = Field(default_factory=dict)
    message: str = ""
    xaddr: str = ""


class OnvifStreamUriInfo(BaseModel):
    ok: bool
    streams: list[dict[str, Any]] = Field(default_factory=list)
    message: str = ""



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
        existing = _existing_cameras_by_ip(st)
        for d in devices:
            _enrich_existing_device(d, existing.get(d["ip"]))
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
    existing = _existing_cameras_by_ip(st)
    data = result.to_dict()
    for d in data["devices"]:
        _enrich_existing_device(d, existing.get(d["ip"]))
    return data


@router.post("/onvif/device-info", response_model=OnvifDeviceInfoResponse)
def onvif_device_info_route(payload: OnvifDeviceInfoRequest) -> OnvifDeviceInfoResponse:
    """用已添加摄像头自己的拉流凭据，带鉴权读取 ONVIF 设备信息并缓存到摄像头。

    凭据来自 cam.pull_url，仅用于本次 SOAP 请求；不写日志、不进返回结果。
    缓存的 onvif_info 会在后续 ONVIF 发现结果里回填给「已添加」的设备。
    """
    st = get_state()
    cam = st.db.get_camera(payload.camera_id)
    if cam is None:
        raise HTTPException(404, "摄像头不存在")
    cached = cam.onvif_info.model_dump() if cam.onvif_info else {}
    if st.stub:
        info = OnvifDeviceInfo(
            manufacturer="Demo", model="IPC-Demo", serial_number="DEMO0001",
            firmware_version="1.0", hardware_id="HW-DEMO",
            xaddr="http://192.168.50.154/onvif/device_service", fetched_at=now_iso(),
        )
        cam.onvif_info = info
        st.db.save_camera(cam)
        return OnvifDeviceInfoResponse(
            ok=True, info=info.model_dump(), message="演示模式：返回假设备信息", xaddr=info.xaddr
        )
    try:
        targets, username, password = onvif_targets_from_pull_url(cam.pull_url)
    except ValueError as exc:
        return OnvifDeviceInfoResponse(ok=False, info=cached, message=str(exc))
    timeout_s = payload.timeout_s if payload.timeout_s is not None else max(3.0, st.settings.onvif_timeout_s)
    last_exc: Exception | None = None
    for xaddr in targets:
        try:
            raw = onvif_get_device_info(xaddr, username, password, timeout_s=timeout_s)
        except PermissionError as exc:
            return OnvifDeviceInfoResponse(ok=False, info=cached, message=str(exc), xaddr=xaddr)
        except (ValueError, RuntimeError) as exc:
            last_exc = exc
            continue  # 连接失败时试下一个候选地址（如非标准 RTSP/ONVIF 端口）
        info = OnvifDeviceInfo(**raw, xaddr=xaddr, fetched_at=now_iso())
        cam.onvif_info = info
        st.db.save_camera(cam)   # 仅缓存静态信息，不涉及管道配置，无需 supervisor.sync()
        return OnvifDeviceInfoResponse(
            ok=True, info=info.model_dump(), message="已获取并保存设备信息", xaddr=xaddr
        )
    return OnvifDeviceInfoResponse(
        ok=False, info=cached, message=str(last_exc or "获取设备信息失败"), xaddr=targets[0]
    )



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

