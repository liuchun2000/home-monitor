"""VLM 错误分类：上下文超限识别与瞬态/确定性错误判定。"""

from __future__ import annotations

import json
import re
from typing import Any

# 上下文超限的 400 正文（llama.cpp / Ollama 纯文本格式）：
#   "request (12605 tokens) exceeds the available context size (8192 tokens)"
# 仅用于识别文案；不再从正文抽 token 数字——TokenHub/vLLM 等网关的错误体不带数字。
_CONTEXT_OVERFLOW_RE = re.compile(
    r"request\s*\(\d+\s*tokens?\)\s*exceeds the available context size\s*\(\d+\s*tokens?\)",
    re.I,
)

# OpenAI 兼容网关常见"输入 token 超限"错误码。TokenHub: 400003（输入 Token 数超出限制）。
_CONTEXT_OVERFLOW_CODES = {"400003", "context_length_exceeded", "context_length"}
# 超限语义关键词：需同时出现 context/上下文/token 与下列之一，避免把
# "context cancelled" 之类无关错误误判成可自愈的超限。
_OVERFLOW_HINTS = (
    "exceed", "too long", "maximum", "max length", "max context", "limit",
    "overflow", "truncat", "超出", "超过", "过长", "上限", "限制",
)


def _looks_like_context_overflow(text: str) -> bool:
    """文本里是否有明确的"上下文 / 输入 token 超限"语义。"""
    if not text:
        return False
    if _CONTEXT_OVERFLOW_RE.search(text):
        return True
    low = text.lower()
    if not ("context" in low or "上下文" in text or "token" in low):
        return False
    return any(hint in low or hint in text for hint in _OVERFLOW_HINTS)


def is_context_overflow(body: str) -> bool:
    """判断服务端 400 错误体是否为"上下文 / 输入 token 超限"。

    覆盖三类网关，且不依赖错误体里带 token 数字：
      1. TokenHub / OpenAI 兼容 JSON：error.code=400003 或 message 含超限语义；
      2. vLLM / 通用网关 JSON：message "maximum context length ..."；
      3. llama.cpp / Ollama 纯文本：request (N tokens) exceeds ... (M tokens)。
    """
    text = (body or "").strip()
    if not text:
        return False
    data: Any = None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        pass
    if isinstance(data, dict):
        err = data.get("error")
        codes: list[str] = []
        if isinstance(err, dict):
            codes.append(str(err.get("code", "")))
        codes.append(str(data.get("code", "")))
        if any(c.strip().lower() in _CONTEXT_OVERFLOW_CODES for c in codes):
            return True
        if isinstance(err, dict):
            msg = " ".join(str(err.get(k, "")) for k in ("message", "message_zh", "msg"))
            if _looks_like_context_overflow(msg):
                return True
        if _looks_like_context_overflow(str(data.get("message", ""))):
            return True
    return _looks_like_context_overflow(text)


# 确定性错误：重试多少次都一样，直接判失败，不再触发新一轮门控/候选。
# 4xx 里 429(限流) 是唯一值得退避重试的例外，归入瞬态。
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_NETWORK_KEYWORDS = (
    "timeout", "timed out", "connect", "connection", "reset", "eof",
    "unavailable", "temporarily", "overload", "network", "broken pipe",
)
_CONFIG_KEYWORDS = (
    "未安装", "not installed", "importerror", "no module", "404", "not found",
    "model", "401", "403", "unauthorized", "forbidden", "authentication",
)


def classify_vlm_error(error: str, status_code: int | None = None) -> tuple[bool, str]:
    """判定一次 VLM 失败是否值得重试。

    返回 ``(retryable, error_class)``。分类依据（按优先级）：
      1. HTTP 状态码：429/5xx/408 瞬态；其余 4xx 确定性。
      2. 网络关键词（超时/连接失败等）→ 瞬态。
      3. 配置/认证类（缺依赖、404、401/403、模型名错）→ 确定性。
      4. JSON 解析失败（模型稳定输出非 JSON）→ 确定性。

    未知错误判为**可重试**，保持与旧版"任何错误都短重试"的行为兼容；
    真正的边界由 ``vlm_max_retries`` 限定，不会无限重试。
    """
    low = (error or "").lower()
    if status_code is not None:
        if status_code in _RETRYABLE_STATUS:
            return True, "http_transient"
        if 400 <= status_code < 500:
            return False, "http_permanent"
        if status_code >= 500:
            return True, "http_transient"
    if "契约不匹配" in error or "contract" in low:
        return False, "contract_mismatch"
    if any(k in low for k in _CONFIG_KEYWORDS) and "json" not in low:
        return False, "config"
    if any(k in low for k in _NETWORK_KEYWORDS):
        return True, "network"
    if "json" in low or "空内容" in error:
        return False, "parse"
    return True, "unknown"  # 保守兼容：未知错误仍走有限短重试，由 max_retries 兜底
