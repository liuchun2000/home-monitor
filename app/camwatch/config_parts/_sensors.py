"""传感器融合配置（M6）：外部输入（MQTT 订阅 / HTTP）与 VLM 判定融合开关。"""

from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict, Field

from ._env import _env_bool, _env_int


class SensorsSettings(BaseModel):
    model_config = ConfigDict(validate_default=True)

    # 传感器融合总开关：开=传感器状态镜像到绑定的 schedule 规则运行时（触发立即复核、
    # VLM 未命中但传感器 active 时按传感器判定为事件、冲突标注）；关=只存历史与事件总线。
    sensor_fusion_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_SENSOR_FUSION_ENABLED", True)
    )
    # 传感器 MQTT 订阅开关：0=不连接 broker（HTTP 接口仍可用）；复用 CAMWATCH_MQTT_HOST/
    # PORT/USERNAME/PASSWORD 作为 broker 连接参数。
    sensor_mqtt_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_SENSOR_MQTT_ENABLED", False)
    )
    # 传感器订阅主题前缀：订阅 <prefix>/#，主题 <prefix>/<space_id>/<sensor_id>
    # （或 <prefix>/<sensor_id> / <prefix>，空间与传感器 id 可由 payload 提供）。
    sensor_mqtt_topic_prefix: str = Field(
        default_factory=lambda: (
            os.getenv("CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX", "camwatch/sensor").strip().strip("/")
            or "camwatch/sensor"
        )
    )
    sensor_mqtt_client_id: str = Field(
        default_factory=lambda: (
            os.getenv("CAMWATCH_SENSOR_MQTT_CLIENT_ID", "camwatch-sensor").strip()
            or "camwatch-sensor"
        )
    )
    sensor_mqtt_qos: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_SENSOR_MQTT_QOS", 1),
        ge=0, le=2,
    )
