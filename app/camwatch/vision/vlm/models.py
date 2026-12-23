"""VLM 数据模型与公开协议（VlmVerdict / VlmAnalyzer）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

# 保持拆分前 logger 名不变：按 logger 名挂 handler 的调用方与测试依赖它。
logger = logging.getLogger("camwatch.vision.vlm")


@dataclass
class VlmVerdict:
    is_event: bool
    confidence: float
    reason: str
    raw: dict[str, Any]
    elapsed_s: float = 0.0
    error: str = ""
    frames_used: int = 0          # 实际送进模型的帧数（可能因上下文预算被裁剪）
    frames_dropped: int = 0       # 因上下文预算被丢弃的帧数
    # 错误分类：只有瞬态错误值得有限重试；确定性错误重试只会拖延迟、刷屏。
    retryable: bool = False       # 该错误是否为瞬态、值得重试
    error_class: str = ""         # 错误类别（http_transient/http_permanent/network/parse/config/contract_mismatch/queue_*）
    # P4：把端到端耗时拆成排队等待与模型推理，便于定位"慢的是排队还是推理"
    queue_wait_s: float = 0.0
    inference_s: float = 0.0
    # P2：返回体是否满足规则声明的 Schema（False 时 error_class=contract_mismatch）
    contract_ok: bool = True

    @property
    def ok(self) -> bool:
        return not self.error


@runtime_checkable
class VlmAnalyzer(Protocol):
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
    ) -> VlmVerdict:
        ...
