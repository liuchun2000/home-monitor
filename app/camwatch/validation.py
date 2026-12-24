"""契约校验深度（契约 1.5）：统一校验报告与运行期返回值轻量校验器。

设计目标：
  - 装配期 ``registry.validate_component`` 把「成员存在性 + 宽松签名 + 必须同步」
    汇总成结构化报告（``ValidationReport`` / ``ValidationIssue``），供 ``--check``、
    ``/api/health`` 与装配降级共用结构化报告，而不是只有一条字符串原因；
  - 运行期 ``ComponentGuard`` 在每个组件方法返回后调用 :func:`validate_return` 做
    轻量 duck-typing 校验：返回值明显不符合公开契约（如 ``detect`` 返回 ``None``）
    时记录违约并计为一次失败（触发熔断/降级），而不是把坏结果静默传进管道；
  - 校验器刻意保持宽松：只校验宿主真正会访问的字段/类型，允许等价序列与自定义
    实现，不要求与 ``camwatch.contracts`` 的 dataclass 完全同型（第三方插件可用
    自己的轻量对象满足鸭子类型）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Callable

__all__ = [
    "ValidationIssue", "ValidationReport", "RETURN_VALIDATORS",
    "validate_return", "safe_default", "safe_default_for",
]


@dataclass(frozen=True)
class ValidationIssue:
    """单条校验问题：code 为机器可读分类，severity 为 error（会降级）或 warning。"""

    code: str
    method: str
    severity: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "method": self.method,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass(frozen=True)
class ValidationReport:
    """一次 ``validate_component`` 的结构化结果（可 JSON 序列化进健康接口）。"""

    kind: str
    name: str
    contract: str | None
    ok: bool
    status: str
    issues: tuple[ValidationIssue, ...] = field(default_factory=tuple)
    deep: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "contract": self.contract,
            "ok": self.ok,
            "status": self.status,
            "deep": self.deep,
            "issues": [i.as_dict() for i in self.issues],
        }


# --------------------------------------------------------------------------- helpers
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_seq(value: Any) -> bool:
    return isinstance(value, (list, tuple))


def _type_name(value: Any) -> str:
    return type(value).__name__


def _check_detections(value: Any) -> str | None:
    if not _is_seq(value):
        return f"应返回 list[Detection]，实际返回 {_type_name(value)}"
    for idx, item in enumerate(value[:8]):
        for attr in ("class_name", "confidence", "bbox"):
            if not hasattr(item, attr):
                return f"返回列表第 {idx} 项缺少字段 {attr}（实际 {_type_name(item)}）"
        if not isinstance(item.class_name, str):
            return f"返回列表第 {idx} 项的 class_name 应为 str，实际 {_type_name(item.class_name)}"
        if not _is_number(item.confidence):
            return f"返回列表第 {idx} 项的 confidence 应为数值，实际 {_type_name(item.confidence)}"
        box = item.bbox
        if not (_is_seq(box) and len(box) == 4):
            return f"返回列表第 {idx} 项的 bbox 应为长度 4 的序列"
    return None


def _check_vlm_verdict(value: Any) -> str | None:
    if value is None:
        return "应返回 VlmVerdict，实际返回 None"
    for attr in ("is_event", "confidence", "reason"):
        if not hasattr(value, attr):
            return f"返回值缺少字段 {attr}（实际 {_type_name(value)}）"
    if not isinstance(value.is_event, bool):
        return f"is_event 应为 bool，实际 {_type_name(value.is_event)}"
    if not _is_number(value.confidence):
        return f"confidence 应为数值，实际 {_type_name(value.confidence)}"
    if not isinstance(value.reason, str):
        return f"reason 应为 str，实际 {_type_name(value.reason)}"
    return None


def _check_pose(value: Any) -> str | None:
    if value is None:
        return None
    for attr in ("score", "is_fall"):
        if not hasattr(value, attr):
            return f"返回值缺少字段 {attr}（实际 {_type_name(value)}）"
    if not _is_number(value.score):
        return f"score 应为数值，实际 {_type_name(value.score)}"
    if not isinstance(value.is_fall, bool):
        return f"is_fall 应为 bool，实际 {_type_name(value.is_fall)}"
    return None


def _check_face(value: Any) -> str | None:
    if value is None:
        return "应返回 FaceAssessment，实际返回 None"
    for attr in ("known", "similarity", "faces"):
        if not hasattr(value, attr):
            return f"返回值缺少字段 {attr}（实际 {_type_name(value)}）"
    if not isinstance(value.known, bool):
        return f"known 应为 bool，实际 {_type_name(value.known)}"
    if not _is_number(value.similarity):
        return f"similarity 应为数值，实际 {_type_name(value.similarity)}"
    if not isinstance(value.faces, int) or isinstance(value.faces, bool):
        return f"faces 应为 int，实际 {_type_name(value.faces)}"
    return None


def _check_bool(value: Any) -> str | None:
    if not isinstance(value, bool):
        return f"应返回 bool，实际返回 {_type_name(value)}"
    return None


def _check_decision(value: Any) -> str | None:
    if value is None or not hasattr(value, "deliver"):
        return f"应返回 NotifyDecision（需有 deliver 字段），实际 {_type_name(value)}"
    if not isinstance(value.deliver, bool):
        return f"deliver 应为 bool，实际 {_type_name(value.deliver)}"
    evidence = getattr(value, "evidence", None)
    if not callable(evidence):
        return "NotifyDecision 需提供可调用的 evidence() 方法"
    return None


def _check_gate_decision(value: Any) -> str | None:
    if value is None or not hasattr(value, "decision") or not hasattr(value, "passed"):
        return f"应返回 FaceGateDecision（需有 decision/passed），实际 {_type_name(value)}"
    if not isinstance(value.passed, bool):
        return f"passed 应为 bool，实际 {_type_name(value.passed)}"
    raw = value.decision
    allowed = {"stranger", "uncertain", "known", "skip"}
    text = getattr(raw, "value", raw)
    if str(text) not in allowed:
        return f"decision 应为 FaceDecision，实际 {raw!r}"
    return None


def _check_mapping(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return f"应返回 Mapping/dict，实际返回 {_type_name(value)}"
    return None


def _check_non_negative_int(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return f"应返回 int，实际返回 {_type_name(value)}"
    return None


def _check_frame(value: Any) -> str | None:
    if value is None:
        return None  # 无新帧/失败返回 None 是契约允许的
    if isinstance(value, (str, bytes, int, float, bool)):
        return f"应返回帧数组或 None，实际返回 {_type_name(value)}"
    if not hasattr(value, "shape"):
        return f"返回帧缺少 shape 属性（实际 {_type_name(value)}）"
    return None


# (kind, method) -> 轻量返回值校验器；未列出的方法不做返回值类型校验。
RETURN_VALIDATORS: dict[str, dict[str, Callable[[Any], str | None]]] = {
    "detector": {"detect": _check_detections, "track": _check_detections},
    "vlm": {"analyze": _check_vlm_verdict},
    "pose": {"estimate": _check_pose},
    "face": {"recognize": _check_face},
    "notifier": {"publish": _check_bool},
    "face_gate": {"decide": _check_gate_decision},
    "notify_policy": {
        "decide": _check_decision,
        "flush_due": _check_non_negative_int,
        "describe": _check_mapping,
    },
    "stream": {"read": _check_frame, "health": _check_mapping},
    "tracker": {"track": _check_detections},
    "clip_encoder": {},
}


def validate_return(kind: str, method: str, value: Any) -> str | None:
    """校验单个方法返回值；通过返回 None，不通过返回问题描述。"""
    check = RETURN_VALIDATORS.get(kind.lower(), {}).get(method)
    if check is None:
        return None
    return check(value)


# --------------------------------------------------------------------------- 熔断安全默认值
def safe_default_for(kind: str, method: str) -> Any:
    """组件熔断打开时返回的安全默认值（语义：降级/禁用，不误报、不阻塞主链路）。

    详情：
      - detector.detect / tracker.track → ``[]``（视为无目标，不产生告警）；
      - vlm.analyze → 带 error 的 ``VlmVerdict``（主链路按 VLM 失败处理，不误判命中）；
      - pose.estimate → ``None``（姿态门控退回放行）；estimate_all → ``[]``；
      - face.recognize → 空脸 ``FaceAssessment(faces=0)``（门控走无脸跳过，不把家人当陌生人）；
      - notifier.publish → ``False``；notify_policy.decide → ``NotifyDecision(deliver=True)``
        （策略组件故障时与 PolicyNotifier 的「透传」降级口径一致）；
      - face_gate.decide → ``UNCERTAIN/passed=False``（门控故障时不放行告警）；
      - stream.read → ``None``、stream.health → ``{}``；
        notify_policy.describe → ``{}``、flush_due → ``0``；
      - 其余（close/write/bind 等）→ ``None``。
    """
    k = kind.lower()
    try:
        if k in ("detector", "tracker"):
            return []
        if k == "vlm":
            from .contracts import VlmVerdict

            return VlmVerdict(
                is_event=False, confidence=0.0, reason="",
                raw={}, error="组件守卫熔断（连续失败）", error_class="guard_open",
                retryable=True,
            )
        if k == "pose":
            if method == "estimate_all":
                return []
            return None
        if k == "face":
            from .contracts import FaceAssessment

            return FaceAssessment(reason="组件守卫熔断（连续失败）")
        if k == "notifier":
            return False
        if k == "face_gate":
            from .contracts import FaceDecision, FaceGateDecision

            return FaceGateDecision(
                decision=FaceDecision.UNCERTAIN, passed=False,
                reason="组件守卫熔断（连续失败）",
            )
        if k == "notify_policy":
            if method == "decide":
                from .contracts import NotifyDecision

                return NotifyDecision(deliver=True, reason="组件守卫熔断（透传）")
            if method == "describe":
                return {}
            if method == "flush_due":
                return 0
            return None
        if k == "stream":
            if method == "health":
                return {}
            return None
    except Exception:  # noqa: BLE001 - 构造安全默认值失败时退回 None/False/[]
        pass
    return None


def safe_default(kind: str, method: str) -> Any:
    """``safe_default_for`` 的公开别名（便于 monkeypatch / 测试）。"""
    return safe_default_for(kind, method)
