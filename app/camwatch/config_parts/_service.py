"""服务与运维配置：实时预览模式、系统健康阈值、监听地址/鉴权/日志轮转。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str


class ServiceSettings(BaseModel):
    # G 组：实时预览模式。auto=优先 HLS（网关开启 hls: yes）失败回退快照轮询；
    # hls=只用 HLS；snapshot=保持旧行为（/snapshot JPEG 轮询）。
    preview_mode: str = Field(
        default_factory=lambda: (os.getenv("CAMWATCH_PREVIEW_MODE", "auto") or "auto").strip().lower()
    )
    # HLS 基地址（如 http://192.168.1.10:8888）；留空时前端按当前主机名 + :8888 推导。
    hls_base_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_HLS_BASE_URL", "").strip().rstrip("/")
    )

    # E 组：系统健康告警接口阈值（持续 N 秒才报，避免启动/热更新抖动误报）。
    health_sustain_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_HEALTH_SUSTAIN_S", 60)
    )
    health_disk_warn_ratio: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_HEALTH_DISK_WARN", 0.8)
    )
    health_disk_critical_ratio: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_HEALTH_DISK_CRITICAL", 0.95)
    )

    # 服务
    # D11：默认只监听本机，避免家人库/证据图/RTSP 地址直接暴露到局域网；
    # 需要局域网访问时显式设置 CAMWATCH_HOST 并配置 CAMWATCH_API_TOKEN。
    host: str = Field(default_factory=lambda: os.getenv("CAMWATCH_HOST", "127.0.0.1"))
    # 非空时启用令牌鉴权：所有 /api 与 API 文档都要带 Authorization: Bearer <token>
    api_token: str = Field(default_factory=lambda: os.getenv("CAMWATCH_API_TOKEN", ""))
    port: int = Field(default_factory=lambda: _env_int("CAMWATCH_PORT", 8080))
    auto_start: bool = Field(default_factory=lambda: _env_bool("CAMWATCH_AUTO_START", True))
    log_level: str = Field(default_factory=lambda: os.getenv("CAMWATCH_LOG_LEVEL", "INFO"))
    # 日志文件：非空时除终端外也写入该文件；留空则只打印到终端。
    # 默认 data/camwatch.log，可用 CAMWATCH_LOG_FILE 覆盖（相对路径基于工作目录）。
    log_file: str = Field(default_factory=lambda: os.getenv("CAMWATCH_LOG_FILE", "data/camwatch.log"))
    # 日志 rotate（轮转）：
    #   log_max_bytes      单个日志文件超过该字节数就切分为 .1/.2/...；<=0 关闭轮转。
    #   log_backup_count   最多保留的备份个数（不含当前活动文件）；0=不保留备份。
    #   log_total_max_bytes 所有日志文件（活动+备份）总大小上限，超过就删除最老备份；
    #                       <=0 不按总大小清理。轮转/启动时检查，始终保留当前文件。
    log_max_bytes: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_LOG_MAX_BYTES", str(10 * 1024 * 1024)))
    )
    log_backup_count: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_LOG_BACKUP_COUNT", 5)
    )
    log_total_max_bytes: int = Field(
        default_factory=lambda: int(
            os.getenv("CAMWATCH_LOG_TOTAL_MAX_BYTES", str(50 * 1024 * 1024))
        )
    )
