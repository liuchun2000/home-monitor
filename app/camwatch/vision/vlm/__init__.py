"""VLM 客户端：OpenAI 兼容 chat completions，多帧输入 + 强制 JSON 输出。

事件判定由 VLM 完成，但调用方用 EventRule 的 verdict_key / confidence_key 解释结果，
因此这套客户端不绑定任何具体事件语义。StubVlm 用于无模型自测。

P2 契约增强：模型返回经常偏离 Schema（字符串布尔、中文/别名字段、数组包裹、
前后解释文字、并列多个 JSON 对象）。这里统一做「宽松解析 + 类型归一化 + Schema 校验」，
并把「契约不匹配」单独归类为 contract_mismatch（确定性错误），与「模型判未命中」区分开：
前者是配置/提示词问题，会打日志、置降级态；后者是正常业务结论。

拆分后的模块（保持旧导入路径 `camwatch.vision.vlm.*` 不变）：
  - models.py   VlmVerdict / VlmAnalyzer / logger
  - parsing.py  JSON 抽取、字段别名、类型归一、抽帧
  - contract.py Schema 契约校验与判定解释
  - errors.py   上下文超限识别与错误分类
  - client.py   VlmClient（HTTP 调用、上下文预算）
  - stub.py     StubVlm
"""

from __future__ import annotations

from .client import VlmClient
from .contract import interpret_verdict, validate_response_contract
from .errors import classify_vlm_error, is_context_overflow
from .models import VlmAnalyzer, VlmVerdict, logger
from .parsing import (
    _KEY_ALIASES,
    _alias_keys,
    _coerce_bool,
    _coerce_float,
    _extract_json,
    _find_verdict_object,
    _flat_example,
    _is_numeric_value,
    _normalize_keys,
    _trim_frames,
    _unwrap_typed_value,
    _unwrap_verdict_obj,
    trim_frames,
)
from .stub import StubVlm

__all__ = [
    "VlmAnalyzer",
    "VlmVerdict",
    "VlmClient",
    "StubVlm",
    "logger",
    "classify_vlm_error",
    "is_context_overflow",
    "interpret_verdict",
    "validate_response_contract",
    "trim_frames",
]
