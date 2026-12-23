"""StubVlm：按脚本返回判定的无模型测试桩。"""

from __future__ import annotations

from typing import Any

from .contract import interpret_verdict
from .models import VlmVerdict
from .parsing import _normalize_keys


class StubVlm:
    """按脚本返回判定，用于无模型自测。每项为 dict 或 VlmVerdict。"""

    def __init__(self, script: list[dict[str, Any] | VlmVerdict] | None = None) -> None:
        self.script = script or []
        self.calls = 0
        self.frames_seen: list[list[Any]] = []
        self.prompts_seen: list[str] = []
        self.reference_frames_seen: list[list[Any]] = []

    def analyze(
        self,
        frames: list[Any],
        prompt: str,
        schema: dict[str, Any],
        *,
        verdict_key: str = "is_event",
        verdict_value: Any = True,
        confidence_key: str = "confidence",
        confidence_threshold: float = 0.6,
        reference_frames: list[Any] | None = None,
        **_kwargs: Any,
    ) -> VlmVerdict:
        self.calls += 1
        self.frames_seen.append(frames)
        self.prompts_seen.append(prompt)
        self.reference_frames_seen.append(list(reference_frames or []))
        if not self.script:
            return VlmVerdict(False, 0.0, "stub 默认不命中", {}, error="stub 无脚本")
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, VlmVerdict):
            return item
        raw = dict(item)
        obj = _normalize_keys(raw, (verdict_key, confidence_key, "reason", "description"))
        is_event, conf, reason, _ = interpret_verdict(
            obj, verdict_key=verdict_key, verdict_value=verdict_value,
            confidence_key=confidence_key, confidence_threshold=confidence_threshold,
        )
        return VlmVerdict(
            is_event=is_event,
            confidence=conf,
            reason=reason,
            raw=raw,
        )
