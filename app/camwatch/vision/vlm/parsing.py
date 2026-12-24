"""VLM 返回体的宽松解析与字段归一（JSON 抽取、别名、布尔/数值归一、抽帧）。"""

from __future__ import annotations

import json
from typing import Any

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


# 供 sampler 在提交前按同一预算主动抽帧（别名供内部与测试引用）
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
