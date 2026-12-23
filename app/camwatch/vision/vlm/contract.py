"""VLM 返回体的 Schema 契约校验与判定解释。"""

from __future__ import annotations

from typing import Any

from .models import logger
from .parsing import (
    _coerce_bool,
    _coerce_float,
    _is_numeric_value,
    _unwrap_verdict_obj,
)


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
