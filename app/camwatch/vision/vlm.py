"""VLM 客户端：OpenAI 兼容 chat completions，多帧输入 + 强制 JSON 输出。

事件判定由 VLM 完成，但调用方用 EventRule 的 verdict_key / confidence_key 解释结果，
因此这套客户端不绑定任何具体事件语义。StubVlm 用于无模型自测。

P2 契约增强：模型返回经常偏离 Schema（字符串布尔、中文/别名字段、数组包裹、
前后解释文字、并列多个 JSON 对象）。这里统一做「宽松解析 + 类型归一化 + Schema 校验」，
并把「契约不匹配」单独归类为 contract_mismatch（确定性错误），与「模型判未命中」区分开：
前者是配置/提示词问题，会打日志、置降级态；后者是正常业务结论。
"""

from __future__ import annotations

import base64
import json
import logging
import math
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


# 常见字段名别名：模型把 Schema 字段名翻译/改写时仍可读出结论。
_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "is_event": (
        "is_event", "isevent", "isEvent", "event", "hit", "is_hit", "occurred",
        "是否发生", "是否摔倒", "是否命中", "是否异常", "发生", "命中", "有事件", "是否",
    ),
    "confidence": ("confidence", "conf", "score", "置信度", "置信度分数", "置信分", "把握"),
    "reason": ("reason", "原因", "判断依据", "依据", "理由", "判定依据"),
    "description": ("description", "desc", "画面描述", "描述", "内容描述"),
}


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


def _alias_keys(key: str) -> set[str]:
    """为一个规范字段名生成可接受的别名集合（含自定义 verdict_key 的宽松形式）。"""
    low = (key or "").strip().lower()
    aliases = set(_KEY_ALIASES.get(low, ()))
    aliases.update({key, low, low.replace("_", ""), low.replace("-", "")})
    return aliases


def _normalize_keys(obj: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """把别名字段复制到规范字段名，返回浅拷贝（不改原始 raw，保留审计原貌）。"""
    out = dict(obj)
    lookup = {str(k).strip().lower(): k for k in obj}
    for key in keys:
        if key in out:
            continue
        for alias in _alias_keys(key):
            hit = lookup.get(alias.strip().lower())
            if hit is not None:
                out[key] = obj[hit]
                break
    return out


def _extract_json(text: str, verdict_key: str = "is_event") -> dict[str, Any]:
    """从模型回复里抠出 JSON 对象。

    比"首个 { 到末个 }"更稳：用 JSONDecoder 逐位置扫描所有可解析对象，
    容忍 ```json 包裹、前后解释文字、以及「说明对象 + 结论对象」并列返回。
    优先选含 verdict_key（或其别名）的对象；都没有时返回信息量最大的那个。
    """
    if not text:
        raise ValueError("VLM 返回空内容")
    decoder = json.JSONDecoder()
    spans: list[tuple[int, int, dict[str, Any]]] = []
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            continue
        if isinstance(obj, dict):
            spans.append((i, end, obj))
    if not spans:
        raise ValueError(f"VLM 未返回 JSON: {text[:200]!r}")
    # 只保留"顶层"对象：从嵌套 { 解析出的子对象不应覆盖原始返回，
    # 否则证据里 raw 会丢掉外层包装（D19 要求保留模型原始返回供审计）。
    tops = [
        s for s in spans
        if not any(o[0] < s[0] and s[1] <= o[1] for o in spans)
    ]
    candidates = [s[2] for s in (tops or spans)]
    aliases = _alias_keys(verdict_key)
    for obj in candidates:
        if any(str(k).strip().lower() in aliases for k in obj):
            return obj

    def has_nested_verdict(obj: dict[str, Any]) -> bool:
        for value in obj.values():
            children = value if isinstance(value, (list, tuple)) else [value]
            for child in children:
                if isinstance(child, dict) and any(
                    str(k).strip().lower() in aliases for k in child
                ):
                    return True
        return False

    # 嵌套结构里含判定字段的优先，其次取字段最多的（说明性对象通常字段很少）
    return max(candidates, key=lambda o: (has_nested_verdict(o), len(o)))


def _flat_example(
    schema: dict[str, Any], verdict_key: str, verdict_value: Any, confidence_key: str
) -> str:
    """按 Schema 生成一个"扁平实例"示例，而不是回显 Schema 本身。

    背景：把完整 JSON Schema 文本塞进 prompt 会诱导部分服务（tokenhub 实测）
    把 Schema 当模板回填，输出 {"type":..., "value":...} 包装。给一个值就是
    标量的具体示例，锚定"输出实例、不要输出结构"的预期，格式漂移明显下降。
    """
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict) or not props:
        return json.dumps(
            {verdict_key: verdict_value, confidence_key: 0.9, "reason": "简短判断依据"},
            ensure_ascii=False,
        )
    sample: dict[str, Any] = {}
    for key, spec in props.items():
        typ = (spec or {}).get("type") if isinstance(spec, dict) else None
        if key == verdict_key:
            sample[key] = verdict_value
        elif key == confidence_key:
            sample[key] = 0.9
        elif typ == "boolean":
            sample[key] = True
        elif typ in ("number", "integer"):
            sample[key] = 0.9
        else:
            sample[key] = "简短文字"
    return json.dumps(sample, ensure_ascii=False)


def _trim_frames(frames: list[Any], limit: int) -> list[Any]:
    """上下文超限时均匀抽帧，并强制保留时间窗口的首帧与尾帧。"""
    limit = max(1, int(limit))
    if len(frames) <= limit:
        return list(frames)
    if limit == 1:
        return [frames[len(frames) // 2]]
    idxs = sorted({round(i * (len(frames) - 1) / (limit - 1)) for i in range(limit)})
    return [frames[i] for i in idxs]


# 供 sampler 在提交前按同一预算主动抽帧（测试仍可用旧私有名）
trim_frames = _trim_frames


def _find_verdict_object(raw: dict[str, Any], verdict_key: str) -> dict[str, Any]:
    """兼容模型把判定值填回 Schema 后返回的嵌套/数组结构，并归一字段名。

    某些 OpenAI 兼容服务在 response_format=json_object + prompt 内嵌 Schema 的约束下，
    会返回 ``{"type": "object", "properties": {"is_event": true, ...}}``，
    而不是 Schema 的实例 ``{"is_event": true, ...}``。只读最外层会把 true 误判为
    false。这里 BFS 逐级查找实际判定对象（含 list 包裹），保留原始 raw 供证据审计。
    """
    pending: list[Any] = [raw]
    seen: set[int] = set()
    aliases = _alias_keys(verdict_key)
    norm_keys: tuple[str, ...] = (verdict_key, "confidence", "reason", "description")
    pool: list[dict[str, Any]] = []

    def collect(value: Any) -> None:
        """递归收集所有层级的 dict，供判定对象跨层补齐 confidence/reason。"""
        if isinstance(value, dict):
            if all(id(value) != id(x) for x in pool):
                pool.append(value)
            for child in value.values():
                collect(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                collect(child)

    collect(raw)

    def backfill(obj: dict[str, Any]) -> dict[str, Any]:
        """判定字段在 A 层、置信/reason 在 B 层时，从遍历过的层里补齐。"""
        out = dict(obj)
        for key in norm_keys:
            if key in out:
                continue
            for src in pool:
                cand = _normalize_keys(src, (key,))
                if key in cand:
                    out[key] = cand[key]
                    break
        return out

    while pending:
        item = pending.pop(0)
        if isinstance(item, (list, tuple)):
            pending.extend(item)
            continue
        if not isinstance(item, dict) or id(item) in seen:
            continue
        seen.add(id(item))
        pool.append(item)
        normalized = _normalize_keys(item, norm_keys)
        if any(str(k).strip().lower() in aliases for k in normalized):
            return backfill(normalized)
        # 优先检查已知包装层，避免先碰到无关描述字段。
        wrapper_keys = ("properties", "json", "data", "output", "result", "results", "items")
        wrappers = [item.get(key) for key in wrapper_keys]
        pending.extend(child for child in wrappers if isinstance(child, (dict, list, tuple)))
        pending.extend(
            child for child in item.values()
            if isinstance(child, (dict, list, tuple)) and all(child is not wrapper for wrapper in wrappers)
        )
    return backfill(_normalize_keys(raw, norm_keys))


def _unwrap_typed_value(value: Any) -> Any:
    """解包模型把 JSON Schema 当模板回填时产生的 ``{"type":..., "value":...}`` 叶子。

    某些 OpenAI 兼容服务（如 tokenhub）在 ``response_format=json_object`` +
    prompt 内嵌 Schema 时，会把每个字段值也写成带 ``type`` 的对象：
        {"is_event": {"type": "boolean", "value": true}, ...}
    而不是 Schema 的实例 {"is_event": true, ...}。这里递归取 ``value``，
    让契约校验与判定读到真实标量。只认同时含 ``type`` 和 ``value`` 两个键的
    dict，避免误伤合法的对象类型字段；``raw`` 始终保留原文供审计。
    """
    seen: set[int] = set()
    cur = value
    while isinstance(cur, dict) and "type" in cur and "value" in cur:
        if id(cur) in seen:  # 防御异常自引用
            break
        seen.add(id(cur))
        cur = cur["value"]
    return cur


def _unwrap_verdict_obj(obj: dict[str, Any]) -> dict[str, Any]:
    """对判定对象的每个字段值做 ``{"type","value"}`` 解包，返回浅拷贝。"""
    return {k: _unwrap_typed_value(v) for k, v in obj.items()}


def _coerce_bool(value: Any) -> Any:
    """把字符串/数值布尔归一成 bool，其余原样返回（便于与 verdict_value 比较）。"""
    value = _unwrap_typed_value(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "y", "是", "命中", "发生", "有", "hit", "on"}:
            return True
        if low in {"false", "0", "no", "n", "否", "未命中", "未发生", "无", "off"}:
            return False
    return value


def _is_numeric_value(value: Any) -> bool:
    """契约校验用：该值能否被归一成数值（数值 / 数值字符串 / 百分数字符串）。

    与 _coerce_float 的区别：后者对无法解析的字符串静默返回 0.0，若契约层
    只检查 isinstance(value, (int,float,str)) 就会把"模型输出退化成中文描述"
    伪装成"正常未命中"，永远查不出来。
    """
    value = _unwrap_typed_value(value)
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        try:
            float(value.strip().rstrip("%").strip())
        except ValueError:
            return False
        return True
    return False


def _coerce_float(value: Any) -> float:
    """置信度归一：数值、数值字符串、百分号字符串都可读。"""
    value = _unwrap_typed_value(value)
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        try:
            num = float(raw.rstrip("%").strip())
        except ValueError:
            return 0.0
        return num / 100.0 if raw.endswith("%") and num > 1 else num
    return 0.0


def validate_response_contract(
    obj: dict[str, Any],
    schema: dict[str, Any],
    *,
    verdict_key: str,
    confidence_key: str,
) -> list[str]:
    """按规则声明的 Schema 校验判定对象，返回问题描述（空列表=契约满足）。

    只做"必然导致判定失效"的校验：判定/置信字段是否存在、required 是否齐全、
    boolean/number/string 类型是否可归一。额外字段一律容忍（模型爱加解释）。
    schema={} 或没有 properties 时跳过结构校验，但判定字段仍必须存在。
    """
    obj = _unwrap_verdict_obj(obj)
    problems: list[str] = []
    # 只有判定/置信字段是"硬必填"；reason/description 等解释性字段经常省略，
    # 不该把一次有效判定打成契约失败（只记 warning）。
    hard_keys = {verdict_key, confidence_key}
    if verdict_key not in obj:
        problems.append(f"缺少判定字段 {verdict_key}（含别名也未找到）")
    props = schema.get("properties") if isinstance(schema, dict) else None
    required = (schema.get("required") or []) if isinstance(schema, dict) else []
    for key in required:
        if key not in obj:
            if key in hard_keys:
                problems.append(f"缺少必填字段 {key}")
            else:
                logger.info("VLM 返回缺少解释性字段 %s（不影响判定，已容忍）", key)
    if isinstance(props, dict) and props:
        for key, spec in props.items():
            if not isinstance(spec, dict):
                continue
            typ = spec.get("type")
            if key in ("type", "required"):
                continue
            if key not in obj or typ not in ("boolean", "number", "integer", "string"):
                continue
            value = obj[key]
            if typ == "boolean" and not isinstance(_coerce_bool(value), bool):
                problems.append(f"{key} 应为 boolean，实际 {value!r}")
            elif typ in ("number", "integer") and not _is_numeric_value(value):
                problems.append(f"{key} 应为 number（可归一为数值），实际 {value!r}")
            elif typ == "string" and not isinstance(value, (str, int, float)):
                problems.append(f"{key} 应为 string，实际 {value!r}")
        if verdict_key not in props:
            problems.append(f"判定字段 {verdict_key} 不在 vlm_schema.properties 中")
        # confidence_key 允许不在 properties 里（Schema 常只声明最小字段集），
        # 缺字段时 conf=0 被阈值挡掉并在日志里可见，不按契约失败处理。
    return problems


def interpret_verdict(
    obj: dict[str, Any],
    *,
    verdict_key: str,
    verdict_value: Any,
    confidence_key: str,
    confidence_threshold: float,
) -> tuple[bool, float, str, str]:
    """从归一后的判定对象读出 (命中, 置信度, reason, description)。"""
    obj = _unwrap_verdict_obj(obj)
    hit = _coerce_bool(obj.get(verdict_key)) == _coerce_bool(verdict_value)
    conf = _coerce_float(obj.get(confidence_key, 0.0))
    reason = str(obj.get("reason", "") or "")
    description = str(obj.get("description", "") or "")
    return bool(hit and conf >= confidence_threshold), conf, reason, description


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
        prompt_tokens: int = 800,
        output_reserve_tokens: int = 512,
        context_overflow_retries: int = 1,
        response_format: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.jpeg_quality = jpeg_quality
        # 上下文预算（模型配置参数，见 config.py 的 CAMWATCH_VLM_*）：
        # context_tokens 为模型上下文窗口，output_reserve_tokens 给模型输出预留，
        # 输入预算 = context - output_reserve；超了服务端直接 400。
        self.context_tokens = context_tokens
        self.tokens_per_image = max(1, tokens_per_image)
        self.prompt_tokens = max(0, prompt_tokens)
        self.output_reserve_tokens = max(0, int(output_reserve_tokens))
        # 自适应参数只影响"本次请求怎么重试"，不写回 context/tokens 预算：
        # VlmClient 是全局单例，改预算会让一次超限污染所有摄像头的后续请求。
        self.context_overflow_retries = max(0, int(context_overflow_retries))
        self.response_format = bool(response_format)
        self._client: Any = None

    @property
    def input_budget_tokens(self) -> int:
        """请求输入 token 预算 = 模型上下文窗口 − 输出预留（至少留 256）。"""
        return max(256, self.context_tokens - self.output_reserve_tokens)

    @property
    def max_frames(self) -> int:
        """按配置的静态 prompt 预算能送的最大帧数（至少 1 帧）。"""
        return max(1, (self.input_budget_tokens - self.prompt_tokens) // self.tokens_per_image)

    def _overflow_retry_frames(self, body: str, current: int) -> int:
        """上下文超限（400）时给出重试帧数：当前实际帧数减半，最低 1 帧。

        返回 0 表示"本次错误不是上下文超限，或已减到 1 帧无可再减"，调用方应直接
        失败。纯判断 + 计算，不改实例级预算（context_tokens / tokens_per_image），
        避免一个摄像头的超限污染所有 worker 共享的客户端。
        """
        if current <= 1 or not is_context_overflow(body):
            return 0
        return max(1, current // 2)

    def _prompt_budget_tokens(self, prompt: str) -> int:
        """本次请求的 prompt token 预算：配置下限与实际内容估算取大者。

        客户端还要拼格式指令、扁平输出示例、每张图的 [帧 n/N] 标签，中文约
        1 token/字。按 0.8 系数保守估算文本长度，另计固定开销，避免长 prompt
        （不确定带注入的比对指令 + 参考照说明）把帧预算顶到边界而返回 400。
        """
        fixed_overhead = 400
        estimated = math.ceil((len(prompt or "") + fixed_overhead) * 0.8)
        return max(self.prompt_tokens, estimated)

    def frame_limit(self, prompt: str = "", references: int = 0) -> int:
        """本次实际可送的监控帧数（已扣除参考照占用的图片预算与输出预留）。

        sampler 用它在提交前主动抽帧，VlmClient 内部再用同一结果兜底一次，
        避免"选 8 帧再被裁成 7 帧"每次刷 WARNING、且真实 token 超估算时 400。
        """
        budget = max(
            1,
            (self.input_budget_tokens - self._prompt_budget_tokens(prompt))
            // self.tokens_per_image,
        )
        return max(1, budget - max(0, int(references)))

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
        reference_frames: list[Any] | None = None,
    ) -> VlmVerdict:
        started = time.monotonic()
        if not frames:
            return VlmVerdict(False, 0.0, "无帧可分析", {}, error="空帧列表")
        # 不确定带辅助：家人参考照随监控帧一起送 VLM（与帧共用上下文预算，最多 2 张）。
        refs = list(reference_frames or [])[:2]
        # 上下文预算裁剪：宁可少送几帧，也不要让整次请求被 400 拒掉（D15）。
        # 预算同时计入实际 prompt 长度与参考照，sampler 已按 frame_limit 主动抽帧，
        # 这里只作最后防线（正常情况下不会再裁、不再刷 WARNING）。
        # 必须保留首尾：摔倒判定依赖"变化前"和"持续不起"的两端证据，不能简单截掉尾部。
        limit = self.frame_limit(prompt, len(refs))
        used = _trim_frames(frames, limit)
        dropped = max(0, len(frames) - len(used))
        if dropped:
            logger.warning(
                "VLM 输入裁剪: %d 帧 -> %d 帧（上下文 %d tokens，每图约 %d），丢弃 %d 帧",
                len(frames), len(used), self.context_tokens, self.tokens_per_image, dropped,
            )
        status_code: int | None = None
        try:
            for attempt in range(self.context_overflow_retries + 1):
                header = (
                    f"{prompt}\n\n"
                    "只输出一个 JSON 对象，不要任何解释文字。字段名用英文，"
                    f"必须包含 {verdict_key} 和 {confidence_key}。\n"
                    "每个字段直接给出【值本身】（true/false、数字或文字字符串），"
                    "不要写成 {\"type\":..., \"value\":...} 这种带类型包装的结构，"
                    "也不要回显字段的定义/说明。\n"
                    f"输出示例（仅示意结构，值按你的判断填写）：{_flat_example(schema, verdict_key, verdict_value, confidence_key)}"
                )
                if refs:
                    header += f"\n\n以下为家人库参考照片（共 {len(refs)} 张，用于与监控帧中的人脸比对）："
                content: list[dict[str, Any]] = [{"type": "text", "text": header}]
                for idx, ref in enumerate(refs, 1):
                    content.append({"type": "text", "text": f"[家人参考照 {idx}/{len(refs)}]"})
                    content.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{self._encode(ref)}"},
                        }
                    )
                content.append(
                    {"type": "text", "text": f"以下为按时间顺序排列的连续帧（共 {len(used)} 帧）："}
                )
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
                }
                # 默认不发送 response_format：TokenHub 等网关回 400006 不支持该参数；
                # 解析侧已有宽松 JSON + 字段别名 + Schema 校验兜底，不依赖强制 JSON 模式。
                if self.response_format:
                    payload["response_format"] = {"type": "json_object"}
                resp = self._http().post("/chat/completions", json=payload)
                status_code = resp.status_code
                if resp.status_code < 400:
                    break
                # 上下文超限：帧数减半重试，不读服务端 token 数字、不改实例预算。
                # 各网关 400 文案不同（Ollama 纯文本 / TokenHub 400003 / vLLM），
                # 统一按错误码/文案识别；减到 1 帧仍超限则判失败。
                next_n = (
                    self._overflow_retry_frames(resp.text, len(used))
                    if attempt < self.context_overflow_retries else 0
                )
                if next_n:
                    old_n = len(used)
                    used = _trim_frames(frames, next_n)
                    dropped = max(0, len(frames) - len(used))
                    logger.warning(
                        "VLM 上下文超限（HTTP %d）：帧数减半重试 %d -> %d 帧"
                        "（第 %d/%d 次自适应，参考照 %d 张）",
                        resp.status_code, old_n, len(used),
                        attempt + 1, self.context_overflow_retries, len(refs),
                    )
                    continue
                # 把服务端错误正文带出来（如 "exceeds the available context size"），
                # 否则 raise_for_status 只剩 "400 Bad Request"，无法定位原因。
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            raw = _extract_json(text, verdict_key)
            verdict_obj = _find_verdict_object(raw, verdict_key)
            # 模型把 Schema 当模板回填时，叶子值会是 {"type":..., "value":...}；
            # 统一解成裸值再校验/判定/记日志。raw 仍保留原文供审计。
            verdict_obj = _unwrap_verdict_obj(verdict_obj)

            try:
                raw_json = json.dumps(raw, ensure_ascii=False)
            except (TypeError, ValueError):  # pragma: no cover - raw 已是 dict
                raw_json = repr(raw)

            # P2：契约不匹配 ≠ 模型判未命中。前者是 Schema/提示词配置问题，
            # 必须显性报错而不是静默走"未命中"，否则永远查不出为什么不告警。
            problems = validate_response_contract(
                verdict_obj, schema, verdict_key=verdict_key, confidence_key=confidence_key
            )
            if problems:
                detail = "；".join(problems)
                logger.warning("VLM 返回契约不匹配: %s；raw=%s", detail, raw_json)
                return VlmVerdict(
                    False, 0.0, "", raw, elapsed_s=time.monotonic() - started,
                    error=f"VLM 返回契约不匹配: {detail}",
                    retryable=False, error_class="contract_mismatch", contract_ok=False,
                    frames_used=len(used), frames_dropped=dropped,
                    inference_s=time.monotonic() - started,
                )

            is_event, conf, reason, description = interpret_verdict(
                verdict_obj,
                verdict_key=verdict_key, verdict_value=verdict_value,
                confidence_key=confidence_key, confidence_threshold=confidence_threshold,
            )
            # 无论命中与否都打印模型原始判定：之前只有 HTTP 200 OK 没有结果正文，
            # 排查"放行 VLM 后为什么没告警"时看不到模型到底判了什么。这里把完整 JSON
            # （含 description / reason）打出来，便于审计多帧综合结论与身份线索。
            elapsed = time.monotonic() - started
            logger.info(
                "VLM 判定结果: %s=%s（期望 %s），%s=%.2f（阈值 %.2f）→ %s；"
                "reason=%s；description=%s；raw=%s",
                verdict_key, verdict_obj.get(verdict_key), verdict_value,
                confidence_key, conf, confidence_threshold,
                "命中" if is_event else "未命中",
                reason or "(空)", description or "(空)", raw_json,
            )
            return VlmVerdict(
                is_event=is_event,
                confidence=conf,
                reason=reason,
                raw=raw,
                elapsed_s=elapsed,
                frames_used=len(used),
                frames_dropped=dropped,
                inference_s=elapsed,
            )
        except Exception as exc:  # noqa: BLE001
            retryable, error_class = classify_vlm_error(str(exc), status_code)
            return VlmVerdict(
                False, 0.0, "", {}, elapsed_s=time.monotonic() - started, error=str(exc),
                frames_used=len(used), frames_dropped=dropped,
                retryable=retryable, error_class=error_class,
                inference_s=time.monotonic() - started,
            )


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
        **_: Any,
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
