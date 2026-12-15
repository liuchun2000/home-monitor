"""VLM 客户端：OpenAI 兼容 chat completions，多帧输入 + 强制 JSON 输出。

事件判定由 VLM 完成，但调用方用 EventRule 的 verdict_key / confidence_key 解释结果，
因此这套客户端不绑定任何具体事件语义。StubVlm 用于无模型自测。
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

try:
    import cv2  # type: ignore
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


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
    error_class: str = ""         # 错误类别（http_transient/http_permanent/network/parse/config）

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
    ) -> VlmVerdict:
        ...


def _extract_json(text: str) -> dict[str, Any]:
    """从模型回复里抠出 JSON 对象，容忍 ```json 包裹与前后文字。"""
    if not text:
        raise ValueError("VLM 返回空内容")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"VLM 未返回 JSON: {text[:200]!r}")
    return json.loads(text[start : end + 1])


def _trim_frames(frames: list[Any], limit: int) -> list[Any]:
    """上下文超限时均匀抽帧，并强制保留时间窗口的首帧与尾帧。"""
    limit = max(1, int(limit))
    if len(frames) <= limit:
        return list(frames)
    if limit == 1:
        return [frames[len(frames) // 2]]
    idxs = sorted({round(i * (len(frames) - 1) / (limit - 1)) for i in range(limit)})
    return [frames[i] for i in idxs]


def _find_verdict_object(raw: dict[str, Any], verdict_key: str) -> dict[str, Any]:
    """兼容模型把判定值填回 Schema 后返回的嵌套结构。

    某些 OpenAI 兼容服务在 response_format=json_object + prompt 内嵌 Schema 的约束下，
    会返回 ``{"type": "object", "properties": {"is_event": true, ...}}``，
    而不是 Schema 的实例 ``{"is_event": true, ...}``。只读最外层会把 true 误判为
    false。这里按常见包装层逐级查找实际判定对象，同时保留原始 raw 供证据审计。
    """
    pending: list[dict[str, Any]] = [raw]
    seen: set[int] = set()
    while pending:
        item = pending.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        if verdict_key in item:
            return item
        # 优先检查已知包装层，避免先碰到无关描述字段。
        wrapper_keys = ("properties", "json", "data", "output", "result")
        wrappers = [item.get(key) for key in wrapper_keys]
        pending.extend(child for child in wrappers if isinstance(child, dict))
        pending.extend(
            child for child in item.values()
            if isinstance(child, dict) and all(child is not wrapper for wrapper in wrappers)
        )
    return raw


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
    if any(k in low for k in _CONFIG_KEYWORDS) and "json" not in low:
        return False, "config"
    if any(k in low for k in _NETWORK_KEYWORDS):
        return True, "network"
    if "json" in low or "空内容" in error:
        return False, "parse"
    return True, "unknown"  # 保守兼容：未知错误仍走有限短重试，由 max_retries 兜底


class VlmClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 180.0,
        jpeg_quality: int = 80,
        context_tokens: int = 8192,
        tokens_per_image: int = 1100,
        prompt_tokens: int = 400,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.jpeg_quality = jpeg_quality
        # 上下文预算：Ollama 对每张图按固定 token 估算，超了直接 400
        self.context_tokens = context_tokens
        self.tokens_per_image = max(1, tokens_per_image)
        self.prompt_tokens = max(0, prompt_tokens)
        self._client: Any = None

    @property
    def max_frames(self) -> int:
        """按上下文预算能送的最大帧数（至少 1 帧）。"""
        return max(1, (self.context_tokens - self.prompt_tokens) // self.tokens_per_image)

    def _http(self) -> Any:
        if self._client is None:
            try:
                import httpx
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("未安装 httpx，无法调用 VLM") from exc
            self._client = httpx.Client(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout_s,
            )
        return self._client

    def _encode(self, frame: Any) -> str:
        if cv2 is None:
            raise RuntimeError("未安装 opencv-python，无法编码帧")
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
        if not ok:
            raise RuntimeError("帧编码失败")
        return base64.b64encode(buf.tobytes()).decode("ascii")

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
        temperature: float = 0.0,
    ) -> VlmVerdict:
        started = time.monotonic()
        if not frames:
            return VlmVerdict(False, 0.0, "无帧可分析", {}, error="空帧列表")
        # 上下文预算裁剪：宁可少送几帧，也不要让整次请求被 400 拒掉（D15）。
        # 必须保留首尾：摔倒判定依赖“变化前”和“持续不起”的两端证据，不能简单截掉尾部。
        limit = self.max_frames
        used = _trim_frames(frames, limit)
        dropped = max(0, len(frames) - len(used))
        if dropped:
            logger.warning(
                "VLM 输入裁剪: %d 帧 -> %d 帧（上下文 %d tokens，每图约 %d），丢弃 %d 帧",
                len(frames), len(used), self.context_tokens, self.tokens_per_image, dropped,
            )
        status_code: int | None = None
        try:
            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        f"{prompt}\n\n严格按以下 JSON Schema 输出，只输出 JSON 对象本身：\n"
                        f"{json.dumps(schema, ensure_ascii=False)}\n\n"
                        "字段名必须是 Schema 里的英文字段，不得翻译、改写或增加其他字段。\n\n"
                        f"以下为按时间顺序排列的连续帧（共 {len(used)} 帧）："
                    ),
                }
            ]
            for idx, frame in enumerate(used, 1):
                content.append({"type": "text", "text": f"[帧 {idx}/{len(used)}]"})
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{self._encode(frame)}"},
                    }
                )

            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": content}],
                "temperature": temperature,
                "response_format": {"type": "json_object"},
            }
            resp = self._http().post("/chat/completions", json=payload)
            status_code = resp.status_code
            if resp.status_code >= 400:
                # 把服务端错误正文带出来（如 "exceeds the available context size"），
                # 否则 raise_for_status 只剩 "400 Bad Request"，无法定位原因。
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            raw = _extract_json(text)
            verdict_obj = _find_verdict_object(raw, verdict_key)

            hit = verdict_obj.get(verdict_key) == verdict_value
            try:
                conf = float(verdict_obj.get(confidence_key, 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            reason = str(verdict_obj.get("reason", ""))
            return VlmVerdict(
                is_event=bool(hit and conf >= confidence_threshold),
                confidence=conf,
                reason=reason,
                raw=raw,
                elapsed_s=time.monotonic() - started,
                frames_used=len(used),
                frames_dropped=dropped,
            )
        except Exception as exc:  # noqa: BLE001
            retryable, error_class = classify_vlm_error(str(exc), status_code)
            return VlmVerdict(
                False, 0.0, "", {}, elapsed_s=time.monotonic() - started, error=str(exc),
                frames_used=len(used), frames_dropped=dropped,
                retryable=retryable, error_class=error_class,
            )


class StubVlm:
    """按脚本返回判定，用于无模型自测。每项为 dict 或 VlmVerdict。"""

    def __init__(self, script: list[dict[str, Any] | VlmVerdict] | None = None) -> None:
        self.script = script or []
        self.calls = 0
        self.frames_seen: list[list[Any]] = []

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
        **_: Any,
    ) -> VlmVerdict:
        self.calls += 1
        self.frames_seen.append(frames)
        if not self.script:
            return VlmVerdict(False, 0.0, "stub 默认不命中", {}, error="stub 无脚本")
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, VlmVerdict):
            return item
        raw = dict(item)
        hit = raw.get(verdict_key) == verdict_value
        try:
            conf = float(raw.get(confidence_key, 0.0))
        except (TypeError, ValueError):
            conf = 0.0
        return VlmVerdict(
            is_event=bool(hit and conf >= confidence_threshold),
            confidence=conf,
            reason=str(raw.get("reason", "")),
            raw=raw,
        )