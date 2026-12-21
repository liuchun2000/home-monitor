"""路由域：discovery（阶段1 从 routes.py 机械拆出）。"""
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

