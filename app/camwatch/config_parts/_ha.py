"""Home Assistant 原生集成配置（M7）：MQTT Discovery 发布与 HA 服务通知。"""

from __future__ import annotations

import os
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ._env import _env_bool, _env_float

_NODE_ID_RE = re.compile(r"[^a-z0-9_-]+")


def sanitize_ha_node_id(value: str) -> str:
    """HA 节点 id 只保留小写字母/数字/下划线/连字符，空值回退 camwatch。"""
    text = _NODE_ID_RE.sub("_", str(value or "").strip().lower()).strip("_")
    return text or "camwatch"


class HaSettings(BaseModel):
    model_config = ConfigDict(validate_default=True)

    # A：MQTT Discovery（默认关）：开启后复用 CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD
    # 连接 broker，向 <prefix>/binary_sensor/<node>/<object>/config 等发布 retained 配置，
    # 让 Home Assistant 的 MQTT 集成自动发现 camwatch 设备与实体。
    ha_discovery_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_HA_DISCOVERY_ENABLED", False)
    )
    ha_discovery_prefix: str = Field(
        default_factory=lambda: (
            os.getenv("CAMWATCH_HA_DISCOVERY_PREFIX", "homeassistant").strip().strip("/")
            or "homeassistant"
        )
    )
    ha_node_id: str = Field(
        default_factory=lambda: sanitize_ha_node_id(
            os.getenv("CAMWATCH_HA_NODE_ID", "camwatch")
        )
    )

    # B：HA 服务通知（HaNotifier，经 CAMWATCH_NOTIFIER_IMPL=ha 或 CAMWATCH_NOTIFIER_IMPLS 选用）。
    # URL/TOKEN 未配置时该通知通道降级为 Noop（不影响 mqtt 等其它通道与主链路）。
    ha_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_HA_URL", "").strip().rstrip("/")
    )
    ha_token: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_HA_TOKEN", "").strip()
    )
    ha_notify_service: str = Field(
        default_factory=lambda: os.getenv(
            "CAMWATCH_HA_NOTIFY_SERVICE", "persistent_notification.create"
        ).strip()
    )
    ha_notify_timeout_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_HA_NOTIFY_TIMEOUT_S", 5.0),
        ge=0.5, le=60.0,
    )

    @field_validator("ha_discovery_prefix")
    @classmethod
    def _fix_prefix(cls, value: str) -> str:
        return str(value or "").strip().strip("/") or "homeassistant"

    @field_validator("ha_node_id")
    @classmethod
    def _fix_node_id(cls, value: str) -> str:
        return sanitize_ha_node_id(value)

    @field_validator("ha_notify_service")
    @classmethod
    def _fix_service(cls, value: str) -> str:
        parts = [
            part.strip()
            for part in str(value or "").replace("/", ".").split(".")
            if part.strip()
        ]
        if len(parts) != 2:
            raise ValueError(
                "CAMWATCH_HA_NOTIFY_SERVICE 须为 <domain>.<service>（如 notify.mobile_app_phone）"
            )
        return ".".join(parts)
