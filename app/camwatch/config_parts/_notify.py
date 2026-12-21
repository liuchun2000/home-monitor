"""通知配置：MQTT 发布与去重/摘要策略。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str


class NotifySettings(BaseModel):
    # MQTT 通知（P2：把落库事件发布到 emqx 等 broker，可选）
    mqtt_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_MQTT_ENABLED", False)
    )
    mqtt_host: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_HOST", "127.0.0.1"))
    mqtt_port: int = Field(default_factory=lambda: _env_int("CAMWATCH_MQTT_PORT", 1883))
    mqtt_username: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_USERNAME", ""))
    mqtt_password: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_PASSWORD", ""))
    mqtt_topic_prefix: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MQTT_TOPIC_PREFIX", "camwatch/incident")
    )
    mqtt_qos: int = Field(default_factory=lambda: _env_int("CAMWATCH_MQTT_QOS", 1))

    # A 组：通知策略全局默认值（摄像头可在自己的 notify_policy 覆盖；None 时沿用这里）。
    # 静默时段高度依赖家庭习惯，全局默认为空（不静默），按摄像头配置即可。
    # 去重窗口全局默认 0（不去重）；摄像头级 dedup_window_s>0 才聚合。
    notify_dedup_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_NOTIFY_DEDUP_S", 0)
    )
    notify_summary: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_NOTIFY_SUMMARY", False)
    )
