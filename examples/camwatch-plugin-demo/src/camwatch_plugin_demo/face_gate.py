"""示例人脸门控策略：固定放行，演示 FaceGateDecision 构造。"""

from __future__ import annotations

from camwatch.plugins import FaceDecision, FaceGateContext, FaceGateDecision


class PassThroughGate:
    """演示 FaceGatePolicy 契约；decide(ctx) 为纯计算、不写规则状态。"""

    camwatch_contract = "1.1"

    def __init__(self) -> None:
        self.decisions = 0
        self.closed = 0

    def decide(self, ctx: FaceGateContext) -> FaceGateDecision:
        self.decisions += 1
        return FaceGateDecision(
            decision=FaceDecision.KNOWN,
            passed=True,
            reason="demo: 固定放行",
            note={"_decision": FaceDecision.KNOWN.value, "demo": True},
        )

    def close(self) -> None:
        self.closed += 1
