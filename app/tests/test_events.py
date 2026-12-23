"""D2 事件总线验收：订阅顺序、异常隔离、取消订阅、队列模式与装配接线。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.events import INCIDENT_EVENT, EventBus  # noqa: E402


def test_sync_priority_and_registration_order() -> None:
    bus = EventBus()
    seen: list[str] = []
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("a"))
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("b"))
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("first"), priority=100)
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("after_a"), priority=10)
    bus.emit_incident({"id": 1})
    assert seen == ["first", "after_a", "a", "b"]


def test_event_isolation_between_events() -> None:
    bus = EventBus()
    seen: list[str] = []
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("incident"))
    bus.subscribe("other", lambda _: seen.append("other"))
    bus.emit_incident(object())
    bus.emit("other", object())
    assert seen == ["incident", "other"]


def test_handler_exception_is_isolated() -> None:
    bus = EventBus()
    seen: list[str] = []

    def boom(_: Any) -> None:
        raise RuntimeError("boom")

    bus.subscribe(INCIDENT_EVENT, boom, priority=10)
    bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("ok"))
    bus.emit_incident(object())
    assert seen == ["ok"]


def test_unsubscribe_is_idempotent() -> None:
    bus = EventBus()
    seen: list[str] = []
    unsub = bus.subscribe(INCIDENT_EVENT, lambda _: seen.append("x"))
    bus.emit_incident(1)
    unsub()
    unsub()
    bus.emit_incident(2)
    assert seen == ["x"]


def test_subscription_snapshot_during_dispatch() -> None:
    bus = EventBus()
    seen: list[str] = []

    def late(_: Any) -> None:
        seen.append("late")

    def adder(_: Any) -> None:
        seen.append("adder")
        bus.subscribe(INCIDENT_EVENT, late)

    bus.subscribe(INCIDENT_EVENT, adder)
    bus.emit_incident(1)
    assert seen == ["adder"]
    bus.emit_incident(2)
    assert seen == ["adder", "adder", "late"]


def test_queue_mode_dispatches_and_closes() -> None:
    bus = EventBus(async_mode="queue")
    done = threading.Event()
    seen: list[int] = []

    def handler(item: int) -> None:
        seen.append(item)
        if len(seen) == 3:
            done.set()

    bus.subscribe(INCIDENT_EVENT, handler)
    for i in range(3):
        bus.emit_incident(i)
    assert done.wait(2.0), "队列模式应在后台线程派发事件"
    bus.close()
    bus.close()  # 幂等
    assert sorted(seen) == [0, 1, 2]
    with pytest.raises(RuntimeError):
        bus.emit_incident(99)


def test_queue_mode_drops_oldest_when_full() -> None:
    bus = EventBus(async_mode="queue", max_queue=2)
    started = threading.Event()
    release = threading.Event()
    received: list[int] = []
    done = threading.Event()

    def handler(item: int) -> None:
        if item == 0:
            started.set()
            release.wait(2.0)
        received.append(item)
        if item == 4:
            done.set()

    bus.subscribe(INCIDENT_EVENT, handler)
    bus.emit_incident(0)
    assert started.wait(2.0)
    for i in (1, 2, 3, 4):
        bus.emit_incident(i)
    assert bus.dropped == 2, "队列容量 2：1、2 入队，3 顶掉 1，4 顶掉 2"
    release.set()
    assert done.wait(2.0)
    bus.close()
    assert received == [0, 3, 4]


def test_queue_mode_handler_exception_is_isolated() -> None:
    bus = EventBus(async_mode="queue")
    done = threading.Event()
    seen: list[str] = []

    def boom(_: Any) -> None:
        raise ValueError("boom")

    def ok(_: Any) -> None:
        seen.append("ok")
        done.set()

    bus.subscribe(INCIDENT_EVENT, boom, priority=10)
    bus.subscribe(INCIDENT_EVENT, ok)
    bus.emit_incident(object())
    assert done.wait(2.0)
    bus.close()
    assert seen == ["ok"]


def test_invalid_configuration_rejected() -> None:
    with pytest.raises(ValueError):
        EventBus(async_mode="threads")
    with pytest.raises(ValueError):
        EventBus(async_mode="queue", max_queue=0)


def test_build_state_wires_event_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d2-"))
    settings = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    state = None
    try:
        state = build_state(settings)
        assert isinstance(state.event_bus, EventBus)
        assert state.supervisor.on_incident == state.event_bus.emit_incident
        assert isinstance(state.event_subscribers, list)
        assert state.event_subscriber_errors == {}
        extra: list[str] = []
        state.event_bus.subscribe(INCIDENT_EVENT, lambda inc: extra.append(inc.camera_id))
        state.event_bus.emit_incident(type("IncidentStub", (), {"camera_id": "cam-x"})())
        assert extra == ["cam-x"]
    finally:
        if state is not None:
            state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
