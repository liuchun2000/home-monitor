"""组件实现选择：留空走默认实现，非空时按 camwatch.registry 解析。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ._env import _env_float, _env_int, _env_str


class ComponentSettings(BaseModel):
    # B3/D：十类 *_impl 均已接入 api/bootstrap.py::build_state 与 camwatch.registry。
    # face_impl 选人脸识别器，face_gate_impl 选人脸门控判定策略，两者独立。
    detector_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_DETECTOR_IMPL", ""))
    vlm_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_VLM_IMPL", ""))
    pose_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_POSE_IMPL", ""))
    face_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_FACE_IMPL", ""))
    notifier_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_NOTIFIER_IMPL", ""))
    # D3：notifier 多通道广播（逗号分隔有序列表）；与 notifier_impl 互斥
    notifier_impls: str = Field(
        default_factory=lambda: _env_str("CAMWATCH_NOTIFIER_IMPLS", "")
    )
    face_gate_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_FACE_GATE_IMPL", ""))
    # 1.3 通知策略：发不发的裁决（留空走内置 default 策略：静默/去重/摘要）
    notify_policy_impl: str = Field(
        default_factory=lambda: _env_str("CAMWATCH_NOTIFY_POLICY_IMPL", "")
    )
    # 1.2 结构组件：留空走内置默认（video / yolo / ffmpeg）
    stream_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_STREAM_IMPL", ""))
    tracker_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_TRACKER_IMPL", ""))
    clip_encoder_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_CLIP_ENCODER_IMPL", ""))
    # 1.5 failover 多实现（逗号分隔有序链）：vlm/detector 主实现失败/熔断时切下一个；
    # 与同 kind 的单实现 *_IMPL 互斥。
    vlm_impls: str = Field(default_factory=lambda: _env_str("CAMWATCH_VLM_IMPLS", ""))
    detector_impls: str = Field(default_factory=lambda: _env_str("CAMWATCH_DETECTOR_IMPLS", ""))
    # 1.5 插件安全边界：第三方 entry_points 白名单（逗号分隔，如 detector.acme,incident.*）；
    # 留空不限制，内置实现不受影响。
    plugin_allowlist: str = Field(
        default_factory=lambda: _env_str("CAMWATCH_PLUGIN_ALLOWLIST", "")
    )
    # 1.5 组件守卫：连续失败 N 次熔断、冷却秒数、close() 超时保护
    component_guard_threshold: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_COMPONENT_GUARD_THRESHOLD", 3)
    )
    component_guard_cooldown_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_COMPONENT_GUARD_COOLDOWN_S", 30)
    )
    component_guard_close_timeout_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_COMPONENT_GUARD_CLOSE_TIMEOUT_S", 2)
    )
    # 1.5 事件总线：sync（默认，同步派发）| queue（有界队列 + 单后台线程）；队列满丢最旧
    event_bus_mode: str = Field(
        default_factory=lambda: (_env_str("CAMWATCH_EVENT_BUS_MODE", "sync") or "sync").strip().lower()
    )
    event_bus_max_queue: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_EVENT_BUS_MAX_QUEUE", 256)
    )
    # 1.5 事件订阅处理器：单 handler 超时只记统计（同步模式下用于暴露慢订阅者；0=不标记）
    event_handler_warn_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_EVENT_HANDLER_WARN_S", 1.0)
    )
