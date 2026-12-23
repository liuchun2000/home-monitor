"""默认通知策略（DefaultNotifyPolicy）边界测试：静默窗口容错、摘要 timer、发布异常与按天计数降级。"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch import notify_policy as np_mod  # noqa: E402
from camwatch.models import Incident, NotificationPolicy, QuietWindow  # noqa: E402
from camwatch.notify import DefaultNotifyPolicy  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")


def _incident(**kw: Any) -> Incident:
    base: dict[str, Any] = dict(
        camera_id="cam1", rule_id="fall", incident_type="fall",
        severity="warning", title="测试事件",
    )
    base.update(kw)
    return Incident(**base)


class _FakeTimer:
    instances: list["_FakeTimer"] = []

    def __init__(self, delay: float, fn: Any, args: tuple[Any, ...] = ()) -> None:
        self.delay = delay
        self.fn = fn
        self.args = args
        self.daemon = False
        self.started = False
        self.cancelled = False
        _FakeTimer.instances.append(self)

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True


def test_window_hits_invalid_and_zero_length() -> None:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=TZ)
    pol = DefaultNotifyPolicy()
    assert pol._window_hits(SimpleNamespace(start="bad", end="11:00"), now) is False
    assert pol._window_hits(SimpleNamespace(start="10:00", end="10:00"), now) is False
    assert pol._window_hits(object(), now) is False  # 缺 start 属性 → AttributeError 被吞
    assert pol._window_hits(QuietWindow(start="09:00", end="11:00"), now) is True


def test_arm_timer_cancel_and_on_timer_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeTimer.instances.clear()
    monkeypatch.setattr(np_mod.threading, "Timer", _FakeTimer)
    clock = {"mono": 0.0}
    published: list[Any] = []
    pol = NotificationPolicy(enabled=True, dedup_window_s=5.0, summary_notify=True)
    policy = DefaultNotifyPolicy(
        now_fn=lambda: datetime(2026, 12, 21, 10, 0, tzinfo=TZ),
        mono_fn=lambda: clock["mono"],
    )
    policy._auto_timer = True
    policy.bind(lambda inc: published.append(inc) or True)

    r1 = policy.decide(_incident(), pol)
    assert r1.deliver is True and len(_FakeTimer.instances) == 1
    first_timer = _FakeTimer.instances[-1]
    assert first_timer.started and first_timer.daemon
    r2 = policy.decide(_incident(), pol)
    assert r2.dedup_skipped is True and r2.group_count == 2
    assert len(_FakeTimer.instances) == 1  # 同一窗口不重复 arm

    # 新窗口 arm 会取消同 key 的旧 timer
    key = ("cam1", "rule", "fall")
    policy._arm_timer(key, 5.0, 0.0)
    assert len(_FakeTimer.instances) == 2
    assert first_timer.cancelled is True
    latest = _FakeTimer.instances[-1]

    # 旧 timer 的 started 与当前窗口不符 → 不触发结算
    policy._on_timer(key, 99.0)
    assert published == []
    # 当前 timer 到点：补发摘要并清理窗口
    policy._on_timer(key, 0.0)
    assert len(published) == 1
    assert published[0].incident_type == "notify_summary"
    assert not latest.cancelled  # 由 _on_timer 自行 pop，不需要 cancel
    # 重复触发无 entry → 直接返回
    policy._on_timer(key, 0.0)
    assert len(published) == 1


def test_on_timer_swallows_summary_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _FakeTimer.instances.clear()
    monkeypatch.setattr(np_mod.threading, "Timer", _FakeTimer)
    pol = NotificationPolicy(enabled=True, dedup_window_s=5.0, summary_notify=True)
    policy = DefaultNotifyPolicy(mono_fn=lambda: 0.0)
    policy._auto_timer = True
    policy.bind(lambda inc: True)
    policy.decide(_incident(), pol)
    policy.decide(_incident(), pol)

    def boom(entry: Any) -> Any:
        raise RuntimeError("摘要构造失败")

    monkeypatch.setattr(policy, "_summary_incident", boom)
    with caplog.at_level("WARNING"):
        policy._on_timer(("cam1", "rule", "fall"), 0.0)
    assert any("通知摘要发送失败" in rec.getMessage() for rec in caplog.records)


def test_flush_due_cancels_armed_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeTimer.instances.clear()
    monkeypatch.setattr(np_mod.threading, "Timer", _FakeTimer)
    clock = {"mono": 0.0}
    published: list[Any] = []
    pol = NotificationPolicy(enabled=True, dedup_window_s=5.0, summary_notify=True)
    policy = DefaultNotifyPolicy(mono_fn=lambda: clock["mono"])
    policy._auto_timer = True
    policy.bind(lambda inc: published.append(inc) or True)
    policy.decide(_incident(), pol)
    policy.decide(_incident(), pol)
    timer = _FakeTimer.instances[-1]
    assert not timer.cancelled

    clock["mono"] = 1.0
    assert policy.flush_due() == 0  # 窗口未到期
    clock["mono"] = 6.0
    assert policy.flush_due() == 1
    assert timer.cancelled is True
    assert len(published) == 1 and published[0].incident_type == "notify_summary"
    assert policy.flush_due() == 0


def test_publish_summary_without_publisher_and_with_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = DefaultNotifyPolicy(mono_fn=lambda: 0.0)
    summary = _incident(incident_type="notify_summary")
    assert policy._publish_summary(summary) is False  # 尚未 bind 发布器

    def bad_publisher(inc: Any) -> bool:
        raise RuntimeError("通道炸了")

    policy.bind(bad_publisher)
    with caplog.at_level("WARNING"):
        assert policy._publish_summary(summary) is False
    assert any("通知摘要发布失败" in rec.getMessage() for rec in caplog.records)


def test_today_key_fallback_when_now_has_no_date() -> None:
    class WeirdNow:
        def __str__(self) -> str:
            return "2026-12-21T10:00:00+08:00"

    policy = DefaultNotifyPolicy(now_fn=lambda: WeirdNow())
    assert policy._today_key() == "2026-12-21"


def test_close_cancels_all_timers(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeTimer.instances.clear()
    monkeypatch.setattr(np_mod.threading, "Timer", _FakeTimer)
    pol = NotificationPolicy(enabled=True, dedup_window_s=5.0, summary_notify=True)
    policy = DefaultNotifyPolicy(mono_fn=lambda: 0.0)
    policy._auto_timer = True
    policy.bind(lambda inc: True)
    policy.decide(_incident(), pol)
    timer = _FakeTimer.instances[-1]
    policy.close()
    assert timer.cancelled is True
    assert policy._timers == {} and policy._dedup == {}
