"""人脸门控策略的公开契约导入面。

本模块从 ``camwatch.contracts`` 导入策略协议、上下文/决策类型及辅助函数，
供内部模块使用；对外由 ``camwatch.plugins`` 统一发布。契约定义集中在
``camwatch.contracts``，以保证宿主校验与第三方实现引用的是同一份对象。

第三方插件请从 ``camwatch.plugins`` 导入这些符号，不要依赖内部私有模块
``camwatch.pipeline.worker_parts._gate_policy``；契约版本见
``camwatch.plugins.CONTRACT_VERSION``。
"""

from __future__ import annotations

from ..contracts import (
    FaceAssessmentView,
    FaceDecision,
    FaceGateContext,
    FaceGateDecision,
    FaceGateLog,
    FaceGatePolicy,
    FaceRuleView,
    IdentityAnchorView,
    IdentityDecisionView,
    decision_from_note,
    decision_from_rt,
)

__all__ = [
    "FaceDecision", "decision_from_note", "decision_from_rt",
    "FaceAssessmentView", "FaceRuleView",
    "IdentityAnchorView", "IdentityDecisionView",
    "FaceGateContext", "FaceGateLog", "FaceGateDecision", "FaceGatePolicy",
]
