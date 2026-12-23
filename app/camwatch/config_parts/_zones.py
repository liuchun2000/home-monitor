"""空间级区域 ROI 与规则状态持久化配置（M5）。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ._env import _env_bool, _env_float


class ZonesSettings(BaseModel):
    model_config = ConfigDict(validate_default=True)

    # 区域 ROI 裁剪总开关：开启且规则绑定了启用区域时，schedule 规则（窗户/漏水）
    # 先裁剪到区域外接矩形再送 VLM / 做无变化门控；关闭回退全幅（绑定保留不生效）。
    zone_roi_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_ZONE_ROI_ENABLED", True)
    )
    # 区域外接矩形外扩比例（相对区域宽高，0=不扩；每边最多 1.0）。
    zone_roi_pad: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_ZONE_ROI_PAD", 0.1),
        ge=0.0, le=1.0,
    )
    # schedule 规则最近判定结果（last_verdict）持久化：开=跨 worker 重建/进程重启延续
    # 状态翻转基线（已开窗不重复告警、恢复/翻转不漏报）；关=仅内存（旧行为）。
    rule_state_persist: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_RULE_STATE_PERSIST", True)
    )
