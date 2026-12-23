"""人脸门控策略的公开契约（稳定导入路径）。

契约定义已迁至 ``camwatch.contracts``；本模块 re-export 保持既有公开导入路径。
第三方插件请从 ``camwatch.plugins`` 导入这些符号，不要依赖内部私有模块
``camwatch.pipeline.worker_parts._gate_policy``。契约版本见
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
