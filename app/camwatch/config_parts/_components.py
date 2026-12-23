"""组件实现选择：留空走默认实现，非空时按 camwatch.registry 解析。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ._env import _env_str


class ComponentSettings(BaseModel):
    # B2：detector_impl 已接入 api/deps.py::build_state；其余字段预留给 B3 接入。
    detector_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_DETECTOR_IMPL", ""))
    vlm_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_VLM_IMPL", ""))
    pose_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_POSE_IMPL", ""))
    face_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_FACE_IMPL", ""))
    notifier_impl: str = Field(default_factory=lambda: _env_str("CAMWATCH_NOTIFIER_IMPL", ""))
