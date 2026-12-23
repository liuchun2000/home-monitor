"""统一时区工具：全局可配置时区，默认 Asia/Shanghai。

设计要点：
- 项目所有"墙上时间"（事件发生时间、created_at/updated_at 等）统一经此生成/
  转换，存储为带时区偏移的 ISO 8601 字符串（如 ``2026-12-15T10:04:03+08:00``），
  前端直接截取前 19 位即可按配置时区显示。
- ``time.monotonic()`` / ``time.time()`` 属于耗时计量与 epoch，与时区无关，不走这里。
- 全局默认时区取 ``CAMWATCH_TIMEZONE``（未设置即 Asia/Shanghai）；应用启动时由
  Settings.model_post_init 调用 configure_timezone 固化。无效时区名回退到默认值，
  不让一条错误配置拖垮启动。
- 历史数据兼容：旧记录存的是 UTC（``+00:00``），读取时经 to_local_iso 转成当前
  配置时区再展示，无需数据迁移。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from datetime import timezone as _dt_timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Asia/Shanghai"

# 模块级全局时区：默认是 Asia/Shanghai，configure_timezone 在启动时覆盖。
# 用 module global 而非 Settings 实例，是因为 models 的 default_factory（now_iso）
# 无法访问运行时 Settings；与 logging 配置同属进程级全局设定。
_tz: ZoneInfo = ZoneInfo(DEFAULT_TIMEZONE)
_tz_name: str = DEFAULT_TIMEZONE


def configure_timezone(name: str | None) -> str:
    """设置全局时区（IANA 名称，如 Asia/Shanghai、UTC、America/New_York）。

    返回实际生效的时区名。空值取 CAMWATCH_TIMEZONE 环境变量，仍为空则用默认；
    非法名称记录告警并回退默认，保证应用永远有一个可用时区。
    """
    global _tz, _tz_name
    candidate = (name or "").strip() or os.getenv("CAMWATCH_TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        resolved = ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        logger.warning("时区 %r 无效，回退到默认时区 %s", candidate, DEFAULT_TIMEZONE)
        candidate = DEFAULT_TIMEZONE
        resolved = ZoneInfo(DEFAULT_TIMEZONE)
    _tz, _tz_name = resolved, candidate
    return _tz_name


def get_timezone() -> ZoneInfo:
    """返回当前全局时区对象。"""
    return _tz


def get_timezone_name() -> str:
    """返回当前全局时区名（供 API/自检展示）。"""
    return _tz_name


def now_local() -> datetime:
    """当前时刻的 aware datetime（配置时区）。"""
    return datetime.now(_tz)


def now_iso() -> str:
    """当前时刻的 ISO 8601 字符串，带配置时区偏移。

    例：Asia/Shanghai → ``2026-12-15T10:04:03.123456+08:00``。
    """
    return now_local().isoformat()


def normalize_time_bound(value: Any, *, end_of_day: bool = False) -> str:
    """把查询/表单时间统一成配置时区的 ISO 8601；空值返回空串。

    - 纯日期 ``YYYY-MM-DD``：from 取当天 00:00:00，to（end_of_day=True）取当天 23:59:59.999999；
    - 带偏移（``Z`` / ``+08:00``）的 ISO：保持绝对时刻，仅转成配置时区；
    - 无时区的日期时间（如浏览器 datetime-local 的 ``2026-12-20T10:00``）：按配置时区解释；
    - 解析失败抛 ValueError（由路由转成 400，避免脏参数静默返回空结果）。

    历史数据里 UTC 与本地混存时，SQL 侧应使用 ``julianday()`` 比较绝对时刻，
    不要把这里输出的字符串直接做字典序比较。
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            day = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"无法解析时间: {value!r}") from exc
        if end_of_day:
            day = day.replace(hour=23, minute=59, second=59, microsecond=999999)
        return day.replace(tzinfo=_tz).isoformat()
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"无法解析时间: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz)
    return dt.astimezone(_tz).isoformat()


def mono_to_local_iso(mono_ts: float) -> str:
    """把 ``time.monotonic()`` 坐标系的帧时间戳反推成墙上时间（配置时区）。

    SharedFrameSource 用 arrival_ts + buffer_s 作 capture_ts，整条采样时间轴都在
    monotonic 坐标上平移；用 "现在 - (now_monotonic - 帧时刻)" 即可还原该帧对应的
    墙钟时刻（含 buffer_s 平移，正好等于发布时刻），用于事件事发时间 event_ts。
    """
    import time
    from datetime import timedelta

    delta = max(0.0, time.monotonic() - float(mono_ts))
    return (now_local() - timedelta(seconds=delta)).isoformat()


def to_local_iso(value: Any) -> Any:
    """把一个 ISO 8601 字符串转成配置时区的 ISO 字符串；非字符串原样返回。

    - 带偏移的历史 UTC 串（``...+00:00`` / ``...Z``）→ 转成配置时区，时刻不变；
    - 无时区的朴素串 → 按 UTC 解释后再转换（与旧存储语义一致）；
    - 解析失败（脏数据）→ 原样返回，不抛异常，避免一条坏数据影响整页展示。
    对已是配置时区的串是幂等的。
    """
    if not isinstance(value, str) or not value:
        return value
    text = value.strip()
    if not text:
        return value
    # Python 3.11+ 的 fromisoformat 支持尾随 Z
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt_timezone.utc)
    return dt.astimezone(_tz).isoformat()


def iso_to_epoch(value: Any) -> float | None:
    """把 ISO 8601 时间串（或数值 epoch）转成 Unix 秒；非法/空返回 None。

    与 ``to_local_iso`` 的朴素串语义一致：无时区按 UTC 解释；带偏移按绝对时刻。
    供 SQLite 数值时间列排序/范围索引使用，避免对文本 ts 做 julianday()。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt_timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def epoch_to_local_iso(ts: Any) -> str:
    """把 Unix 时间戳（秒，``time.time()``）转成配置时区的 ISO 8601；非法值返回空串。"""
    try:
        return datetime.fromtimestamp(float(ts), _tz).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


__all__ = [
    "DEFAULT_TIMEZONE",
    "configure_timezone",
    "epoch_to_local_iso",
    "get_timezone",
    "get_timezone_name",
    "iso_to_epoch",
    "now_local",
    "now_iso",
    "mono_to_local_iso",
    "normalize_time_bound",
    "to_local_iso",
]
