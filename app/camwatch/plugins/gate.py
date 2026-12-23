"""人脸门控策略的公开契约（稳定导入路径）。

第三方插件请从 ``camwatch.plugins`` 导入这里的符号，不要依赖内部私有模块
``camwatch.pipeline.worker_parts._gate_policy``。契约版本见
``camwatch.plugins.CONTRACT_VERSION``。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

__all__ = [
    "FaceDecision", "decision_from_note", "decision_from_rt",
    "FaceGateContext", "FaceGateLog", "FaceGateDecision", "FaceGatePolicy",
]


class FaceDecision(StrEnum):
    """人脸门控的单帧决策态（值与历史字符串一致，保证证据 JSON 兼容）。"""

    STRANGER = "stranger"
    UNCERTAIN = "uncertain"
    KNOWN = "known"
    SKIP = "skip"


def decision_from_note(note: dict[str, Any] | None) -> FaceDecision | None:
    """从 `gate_notes["face"]` 读取决策；缺字段或未知值返回 None。"""
    if not note:
        return None
    raw = note.get("_decision")
    if raw is None:
        return None
    try:
        return FaceDecision(str(raw))
    except ValueError:
        return None


def decision_from_rt(rt: Any) -> FaceDecision | None:
    """从 `RuleRuntime.face_decision` 读取决策；空值或未知值返回 None。"""
    raw = getattr(rt, "face_decision", None)
    if not raw:
        return None
    try:
        return FaceDecision(str(raw))
    except ValueError:
        return None


@dataclass(frozen=True)
class FaceGateContext:
    """单次人脸门控判定的全部输入。

    规则级阈值（face_threshold / face_empty_as_stranger / face_authoritative 等）
    随 `rule` 传入，全局参数随 `settings` 传入；策略对象本身无规则状态，
    因此进程级单例也能正确处理每条规则与摄像头级 overrides。
    """

    camera_name: str
    fa: Any
    hits: list[Any]
    rule: Any
    settings: Any
    band: float
    ceiling: float
    arbitration: bool
    id_dec: Any = None
    no_face_log: bool = False


@dataclass(frozen=True)
class FaceGateLog:
    """日志规格：纯数据，由 `_face_gate` 用共享 sampler logger 输出。"""

    level: int
    msg: str
    args: tuple[Any, ...] = ()


@dataclass(frozen=True)
class FaceGateDecision:
    """策略输出：决策态、是否放行、状态文案、门控依据快照与日志规格。"""

    decision: FaceDecision
    passed: bool
    reason: str = ""
    note: dict[str, Any] | None = None
    log: FaceGateLog | None = None


class FaceGatePolicy(Protocol):
    """人脸门控策略契约：第三方可通过 `face_gate.<name>` entry_points 替换。"""

    def decide(self, ctx: FaceGateContext) -> FaceGateDecision: ...
