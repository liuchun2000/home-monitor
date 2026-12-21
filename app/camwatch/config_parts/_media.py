"""媒体与设备接入：录像片段、RTSP 中转地址、ONVIF 发现、实时预览模式。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str, detect_local_network


class MediaSettings(BaseModel):
    # D 组：事件触发录像（非 7×24）与保留策略。
    # 触发前取主环帧（640px）+ 触发后按 fps 取实时帧；ffmpeg 编码为 h264 mp4。
    clips_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_CLIPS_ENABLED", True)
    )
    clips_dir: str = Field(default_factory=lambda: os.getenv("CAMWATCH_CLIPS_DIR", "data/clips"))
    clip_pre_s: float = Field(default_factory=lambda: _env_float("CAMWATCH_CLIP_PRE_S", 5))
    clip_post_s: float = Field(default_factory=lambda: _env_float("CAMWATCH_CLIP_POST_S", 15))
    clip_tail_s: float = Field(default_factory=lambda: _env_float("CAMWATCH_CLIP_TAIL_S", 2))
    clip_max_s: float = Field(default_factory=lambda: _env_float("CAMWATCH_CLIP_MAX_S", 30))
    clip_fps: int = Field(default_factory=lambda: _env_int("CAMWATCH_CLIP_FPS", 10))
    clip_width: int = Field(default_factory=lambda: _env_int("CAMWATCH_CLIP_WIDTH", 640))
    clips_retention_days: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_CLIPS_RETENTION_DAYS", 7)
    )
    clips_max_bytes: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_CLIPS_MAX_BYTES", str(10 * 1024**3)))
    )
    ffmpeg_bin: str = Field(default_factory=lambda: os.getenv("CAMWATCH_FFMPEG", "ffmpeg"))

    # 媒体接入：应用只做拉流；摄像头推流目标(mediamtx)的地址，用于生成 pull_url 提示
    media_rtsp_base: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MEDIA_RTSP_BASE", "rtsp://127.0.0.1:8554")
    )

    # ONVIF 摄像头发现：摄像头管理页「ONVIF 发现」用的默认值（前端可覆盖）。
    # 发现分两步：匿名 GetServices 扫网段（不需凭据）→ 用户填账号后用 GetStreamUri 拿流地址。
    # 默认网段自动取本机出口 IP 的 /24（如 192.168.50.0/24）；可用 CAMWATCH_ONVIF_NETWORK 显式覆盖。
    onvif_network: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_ONVIF_NETWORK") or detect_local_network()
    )
    onvif_ports: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_ONVIF_PORTS", "80")
    )  # 逗号分隔的端口，默认只扫 80
    onvif_timeout_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_ONVIF_TIMEOUT", 1.5)
    )
    onvif_concurrency: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_ONVIF_CONCURRENCY", 32)
    )
    onvif_max_hosts: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_ONVIF_MAX_HOSTS", 4096)
    )
