"""组件实现选择：留空走默认实现，非空时按 camwatch.registry 解析。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ._env import _env_str


class ComponentSettings(BaseModel):
    # B3/D：六类 *_impl 均已接入 api/deps.py::build_state 与 camwatch.registry。
    # face_impl 选人脸识别器，face_gate_impl 选人脸门控判定策略，两者独立。
    detector_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_DETECTOR_IMPL", ""))
    vlm_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_VLM_IMPL", ""))
    pose_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_POSE_IMPL", ""))
    face_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_FACE_IMPL", ""))
    notifier_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_NOTIFIER_IMPL", ""))
    face_gate_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_FACE_GATE_IMPL", ""))
