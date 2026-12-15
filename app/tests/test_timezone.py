"""时区可配置自测（无 pytest，按项目惯例直接 python tests/test_timezone.py）。

覆盖：
- 默认 Asia/Shanghai；事件时间 ts 带 +08:00 偏移，且是本地墙上时间；
- configure_timezone 切换时区后新时间按新时区生成；
- 历史 UTC 数据（+00:00 / Z / 朴素串）读入时转成配置时区，时刻不变；
- 非法时区名回退默认，不抛异常；
- Settings 构造即固化全局时区；
- MQTT payload 带 timezone 字段且 ts 为本地时区。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings  # noqa: E402
from camwatch.models import Incident  # noqa: E402
from camwatch.notify import MqttNotifier  # noqa: E402
from camwatch.timeutil import (  # noqa: E402
    DEFAULT_TIMEZONE,
    configure_timezone,
    get_timezone_name,
    now_iso,
    to_local_iso,
)


def _incident(ts: str | None = None) -> Incident:
    kw = dict(
        camera_id="cam1", space_id="s1", rule_id="fall",
        incident_type="fall", severity="critical", title="摔倒",
    )
    if ts is not None:
        kw["ts"] = ts
    return Incident(**kw)  # type: ignore[arg-type]


def test_default_timezone() -> None:
    configure_timezone(None)
    assert get_timezone_name() == DEFAULT_TIMEZONE == "Asia/Shanghai"
    print("PASS: 默认时区 Asia/Shanghai")


def test_now_iso_local_wallclock() -> None:
    configure_timezone("Asia/Shanghai")
    s = now_iso()
    dt = datetime.fromisoformat(s)
    assert dt.utcoffset().total_seconds() == 8 * 3600, s
    # 本地墙上时间与 UTC 相差 8 小时（允许秒级边界抖动）
    utc_now = datetime.now(dt_timezone.utc).replace(tzinfo=None)
    diff = (dt.replace(tzinfo=None) - utc_now).total_seconds()
    assert abs(diff - 8 * 3600) < 5, (diff, s)
    print(f"PASS: now_iso 为本地墙上时间且偏移 +08:00 ({s})")


def test_switch_timezone() -> None:
    configure_timezone("America/New_York")
    assert get_timezone_name() == "America/New_York"
    dt = datetime.fromisoformat(now_iso())
    # 12 月纽约是 EST，偏移 -5 小时
    assert dt.utcoffset().total_seconds() == -5 * 3600, dt
    configure_timezone("Asia/Shanghai")
    print("PASS: 切换时区后新时间按新时区生成")


def test_incident_ts_is_local() -> None:
    configure_timezone("Asia/Shanghai")
    inc = _incident()
    dt = datetime.fromisoformat(inc.ts)
    assert dt.utcoffset().total_seconds() == 8 * 3600, inc.ts
    print(f"PASS: 事件时间 ts 为配置时区 ({inc.ts})")


def test_historical_utc_converted_on_read() -> None:
    configure_timezone("Asia/Shanghai")
    # 同一时刻的三种历史写法
    assert to_local_iso("2026-12-14T02:30:00+00:00") == "2026-12-14T10:30:00+08:00"
    assert to_local_iso("2026-12-14T02:30:00Z") == "2026-12-14T10:30:00+08:00"
    # 朴素串按 UTC 解释
    assert to_local_iso("2026-12-14T02:30:00") == "2026-12-14T10:30:00+08:00"
    # 模型读入时也转换（事件发生时间尤其重要）
    inc = _incident("2026-12-14T02:30:00+00:00")
    assert inc.ts == "2026-12-14T10:30:00+08:00", inc.ts
    print("PASS: 历史 UTC 事件时间读入时转成配置时区，时刻不变")


def test_to_local_idempotent_and_safe() -> None:
    configure_timezone("Asia/Shanghai")
    once = to_local_iso("2026-12-14T02:30:00+00:00")
    assert to_local_iso(once) == once
    # 脏数据原样返回，不抛异常
    assert to_local_iso("not-a-time") == "not-a-time"
    assert to_local_iso(None) is None
    print("PASS: 转换幂等且对脏数据/空值安全")


def test_invalid_timezone_fallback() -> None:
    configure_timezone("Not/AZone")
    assert get_timezone_name() == DEFAULT_TIMEZONE
    configure_timezone("Asia/Shanghai")
    print("PASS: 非法时区回退默认")


def test_settings_configures_timezone() -> None:
    configure_timezone("UTC")  # 先切走
    Settings(timezone="America/New_York", db_path=":memory:", evidence_dir="/tmp/cw-tz")
    assert get_timezone_name() == "America/New_York"
    configure_timezone("Asia/Shanghai")
    print("PASS: Settings 构造即固化全局时区")


def test_mqtt_payload_timezone() -> None:
    configure_timezone("Asia/Shanghai")
    inc = _incident("2026-12-14T02:30:00+00:00")
    data = json.loads(MqttNotifier.payload(inc))
    assert data["timezone"] == "Asia/Shanghai", data
    assert data["ts"] == inc.ts == "2026-12-14T10:30:00+08:00", data
    assert datetime.fromisoformat(data["ts"]).utcoffset().total_seconds() == 8 * 3600
    print("PASS: MQTT payload 带 timezone 且事件时间为配置时区")


def main() -> None:
    try:
        test_default_timezone()
        test_now_iso_local_wallclock()
        test_switch_timezone()
        test_incident_ts_is_local()
        test_historical_utc_converted_on_read()
        test_to_local_idempotent_and_safe()
        test_invalid_timezone_fallback()
        test_settings_configures_timezone()
        test_mqtt_payload_timezone()
    finally:
        configure_timezone("Asia/Shanghai")
    print("全部时区测试通过")


if __name__ == "__main__":
    main()
