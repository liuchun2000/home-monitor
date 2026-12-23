"""宠物状态机配置（M4）：丢失判定阈值、后台评估周期与个体 re-ID 插件选择。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float


class PetsSettings(BaseModel):
    # 宠物丢失跨摄像头状态机总开关：0=不订阅 incident 事件、不启后台评估线程
    # （/api/pets/observe 与 /api/pets/evaluate 手动触发仍可用）。
    pet_monitor_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_PET_MONITOR_ENABLED", True)
    )
    # 空间内任一摄像头最后一次看到宠物后，超过该时长（秒）仍无观测判定为丢失。
    pet_lost_after_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_PET_LOST_AFTER_S", 1800.0),
        ge=0.0, le=604800.0,
    )
    # 后台评估周期（秒）：检查是否存在超时未见的在家宠物并派发 pet_lost。
    pet_eval_interval_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_PET_EVAL_INTERVAL_S", 30.0),
        ge=0.05, le=3600.0,
    )
    # 个体 re-ID 插件名（entry_points 组 camwatch.pet_reid 的入口名）；
    # 空=内置物种级（不做个体识别，按空间+物种归组，边界约定）。
    pet_reid_impl: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_PET_REID_IMPL", "").strip().lower()
    )
