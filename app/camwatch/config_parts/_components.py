"""组件实现选择：留空走默认实现，非空时按 camwatch.registry 解析。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ._env import _env_str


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
