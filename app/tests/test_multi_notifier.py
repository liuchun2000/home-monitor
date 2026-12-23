"""D3 多实现组合验收：通知器 fan-out、配置互斥校验、装配与降级、策略只裁决一次。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch import registry  # noqa: E402
from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.cli import _check_plugins  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.contracts import NotifyDecision  # noqa: E402
from camwatch.models import Incident, NotificationPolicy  # noqa: E402
from camwatch.notify import (  # noqa: E402
    CompositeNotifier,
    NotifierConfigError,
    PolicyNotifier,
    parse_notifier_impls,
)


class RecordingNotifier:
    def __init__(self, name: str = "", *, ok: bool = True,
                 fail_publish: bool = False, fail_close: bool = False) -> None:
        self.name = name
        self.ok = ok
        self.fail_publish = fail_publish
        self.fail_close = fail_close
        self.published: list[Any] = []
        self.closed = 0

    def publish(self, incident: Any) -> bool:
        self.published.append(incident)
        if self.fail_publish:
            raise RuntimeError(f"publish boom: {self.name}")
        return self.ok

    def close(self) -> None:
        self.closed += 1
        if self.fail_close:
            raise RuntimeError(f"close boom: {self.name}")


def _make_incident(**kw: Any) -> Incident:
    base: dict[str, Any] = dict(
        camera_id="cam1", rule_id="fall", incident_type="fall",
        severity="warning", title="测试事件",
    )
    base.update(kw)
    return Incident(**base)


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture()
def fake_notifier(monkeypatch: pytest.MonkeyPatch):
    """注册测试用通知器工厂，返回已创建实例列表；用例结束清理注册表。"""
    created: list[RecordingNotifier] = []
    added: list[str] = []

    def _use(name: str, **kwargs: Any) -> RecordingNotifier:
        def factory(settings: Any) -> RecordingNotifier:
            inst = RecordingNotifier(name, **kwargs)
            created.append(inst)
            return inst

        registry.register("notifier", name, factory)
        added.append(name)
        return RecordingNotifier(name, **kwargs)

    yield _use, created
    for name in added:
        registry._BUILTIN.get("notifier", {}).pop(name, None)


# ------------------------------------------------------------------ Composite


def test_composite_fanout_and_any_success() -> None:
    a = RecordingNotifier("a", ok=True)
    b = RecordingNotifier("b", ok=False)
    comp = CompositeNotifier([a, b])
    inc = _make_incident()
    assert comp.publish(inc) is True
    assert a.published == [inc] and b.published == [inc]


def test_composite_isolates_publish_exception() -> None:
    a = RecordingNotifier("a", fail_publish=True)
    b = RecordingNotifier("b", ok=True)
    comp = CompositeNotifier([a, b])
    inc = _make_incident()
    assert comp.publish(inc) is True
    assert len(a.published) == 1 and b.published == [inc]
    assert comp.publish(inc) is True

    only_fail = CompositeNotifier([RecordingNotifier("x", ok=False), RecordingNotifier("y", ok=False)])
    assert only_fail.publish(inc) is False


def test_composite_close_isolates_exception() -> None:
    a = RecordingNotifier("a", fail_close=True)
    b = RecordingNotifier("b")
    CompositeNotifier([a, b]).close()
    assert a.closed == 1 and b.closed == 1


# ------------------------------------------------------------------ 配置解析


def test_parse_notifier_impls() -> None:
    s = _settings(Path(tempfile.gettempdir()))
    assert parse_notifier_impls(s) == []
    assert parse_notifier_impls(Settings(db_path=":memory:", notifier_impls=" mqtt , ACME ")) == [
        "mqtt", "acme",
    ]
    with pytest.raises(NotifierConfigError, match="互斥"):
        parse_notifier_impls(Settings(db_path=":memory:", notifier_impl="mqtt", notifier_impls="mqtt"))
    with pytest.raises(NotifierConfigError, match="空实现名"):
        parse_notifier_impls(Settings(db_path=":memory:", notifier_impls="mqtt,,acme"))
    with pytest.raises(NotifierConfigError, match="重复实现"):
        parse_notifier_impls(Settings(db_path=":memory:", notifier_impls="mqtt, mqtt"))


def test_notifier_impls_env_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_NOTIFIER_IMPLS", "mqtt,acme")
    s = Settings(db_path=":memory:")
    assert s.notifier_impls == "mqtt,acme"
    assert parse_notifier_impls(s) == ["mqtt", "acme"]


# ------------------------------------------------------------------ 策略只裁决一次


def test_policy_decides_once_before_fanout() -> None:
    class CountingEngine:
        def __init__(self) -> None:
            self.decides = 0
            self.summary_publish: Any = None

        def bind(self, publish: Any) -> None:
            self.summary_publish = publish

        def decide(self, incident: Any, policy: Any) -> NotifyDecision:
            self.decides += 1
            return NotifyDecision(deliver=True)

        def flush_due(self, now: float | None = None) -> int:
            return 0

        def describe(self, camera_id: str, policy: Any) -> dict[str, Any]:
            return {}

    a = RecordingNotifier("a")
    b = RecordingNotifier("b")
    engine = CountingEngine()
    pn = PolicyNotifier(
        CompositeNotifier([a, b]), lambda cid: None, engine=engine,
        default_policy=NotificationPolicy(enabled=True, quiet_windows=[], dedup_window_s=0),
    )
    inc = _make_incident()
    assert pn.publish(inc) is True
    assert engine.decides == 1
    assert a.published == [inc] and b.published == [inc]


# ------------------------------------------------------------------ 装配与降级


def test_build_state_multi_notifier(monkeypatch: pytest.MonkeyPatch, fake_notifier: Any) -> None:
    _use, created = fake_notifier
    _use("n1")
    _use("n2")
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    monkeypatch.setenv("CAMWATCH_NOTIFIER_IMPLS", "n1,n2")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d3-"))
    state = None
    try:
        state = build_state(_settings(tmp))
        assert isinstance(state.notifier, PolicyNotifier)
        assert isinstance(state.notifier._inner, CompositeNotifier)
        assert [inst.name for inst in created] == ["n1", "n2"]
        comp = state.component_status()
        assert comp["members"]["notifier"] == ["n1", "n2"]
        assert comp["impls"]["notifier"] == "n1,n2"
        assert comp["contracts"]["notifier"] == registry.CONTRACT_VERSION
        assert comp["errors"] == {}

        inc = _make_incident()
        assert state.notifier._inner.publish(inc) is True
        assert all(inst.published == [inc] for inst in created)
    finally:
        if state is not None:
            state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    assert all(inst.closed == 1 for inst in created)


def test_build_state_multi_notifier_partial_and_all_failure(
    monkeypatch: pytest.MonkeyPatch, fake_notifier: Any
) -> None:
    _use, created = fake_notifier
    _use("n1")
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d3-"))
    state = None
    try:
        monkeypatch.setenv("CAMWATCH_NOTIFIER_IMPLS", "n1,ghost")
        state = build_state(_settings(tmp))
        comp = state.component_status()
        assert comp["members"]["notifier"] == ["n1"]
        assert comp["impls"]["notifier"] == "n1"
        assert "notifier:ghost" in comp["errors"]
        assert not isinstance(state.notifier._inner, CompositeNotifier)
        state.shutdown()
        state = None

        monkeypatch.setenv("CAMWATCH_NOTIFIER_IMPLS", "ghost1,ghost2")
        state = build_state(_settings(tmp))
        comp = state.component_status()
        assert comp["members"]["notifier"] == [registry.DEFAULT_IMPL["notifier"]]
        assert comp["impls"]["notifier"] == registry.DEFAULT_IMPL["notifier"]
        assert "notifier:ghost1" in comp["errors"] and "notifier:ghost2" in comp["errors"]
    finally:
        if state is not None:
            state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_build_state_rejects_conflicting_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d3-"))
    try:
        s = _settings(tmp, notifier_impl="mqtt", notifier_impls="mqtt")
        with pytest.raises(NotifierConfigError, match="互斥"):
            build_state(s)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_check_plugins_validates_multi_notifier(monkeypatch: pytest.MonkeyPatch, fake_notifier: Any) -> None:
    _use, _ = fake_notifier
    _use("n1")
    _use("n2")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d3-"))
    try:
        lines: list[str] = []
        ok = _check_plugins(
            _settings(tmp, notifier_impls="n1,n2"), stub=True, lines=lines,
        )
        text = "\n".join(lines)
        assert ok is True
        assert "[可用] notifier[n1]" in text and "[可用] notifier[n2]" in text

        conflict_lines: list[str] = []
        ok_conflict = _check_plugins(
            _settings(tmp, notifier_impl="mqtt", notifier_impls="n1"), stub=True,
            lines=conflict_lines,
        )
        assert ok_conflict is False
        assert "互斥" in "\n".join(conflict_lines)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
