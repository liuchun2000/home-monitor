"""契约校验深度与组件守卫（1.5）：结构化报告、返回值校验、熔断、白名单与可观测。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from camwatch import events, registry
from camwatch.api.bootstrap import build_state
from camwatch.api.main import create_app
from camwatch.api.state import set_state
from camwatch.config import Settings
from camwatch.contracts import (
    Detection,
    FaceAssessment,
    FaceDecision,
    FaceGateDecision,
    NotifyDecision,
    VlmVerdict,
)
from camwatch.events import EVENT_ENTRY_POINT_GROUP, EventBus
from camwatch.guards import ComponentGuard, ComponentGuardError, guard_component
from camwatch.validation import safe_default_for, validate_return


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp_path / "t.db"), evidence_dir=str(tmp_path / "ev"),
        face_dir=str(tmp_path / "faces"), clips_dir=str(tmp_path / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _det() -> Detection:
    return Detection("person", 0.9, (0.0, 0.0, 10.0, 10.0))


# --------------------------------------------------------------------------- validate_component
class _GoodDetector:
    def detect(self, frame: Any) -> list[Detection]:
        return []


def test_validate_component_reports_structure_signature_async_and_contract() -> None:
    ok_report = registry.validate_component(
        "detector", _GoodDetector(), name="good", contract="1.5"
    )
    assert ok_report.ok is True and ok_report.status == "ok"
    assert ok_report.as_dict()["deep"] is True and ok_report.issues == ()

    class _Missing:
        pass

    rep = registry.validate_component("detector", _Missing(), name="m")
    assert rep.ok is False and rep.status == "degraded"
    codes = {(i.code, i.method) for i in rep.issues}
    assert ("missing_method", "detect") in codes

    class _NoArgs:
        def detect(self) -> list[Any]:
            return []

    rep = registry.validate_component("detector", _NoArgs())
    assert [i.code for i in rep.issues] == ["signature"]
    assert "detect" in rep.issues[0].message and rep.issues[0].severity == "error"
    # 浅校验只看成员存在性
    assert registry.validate_component("detector", _NoArgs(), deep=False).ok is True

    class _AsyncDetector:
        async def detect(self, frame: Any) -> list[Any]:  # noqa: RUF029
            return []

    rep = registry.validate_component("detector", _AsyncDetector())
    assert not rep.ok and any(i.code == "async_method" for i in rep.issues)

    rep = registry.validate_component("detector", _GoodDetector(), contract="2.0")
    assert not rep.ok and rep.issues[0].code == "contract_version"

    rep = registry.validate_component("detector", None)
    assert not rep.ok and rep.issues[0].code == "component_none"
    # 未登记的自定义 kind 不做校验
    assert registry.validate_component("custom_kind", object()).ok is True


# --------------------------------------------------------------------------- validate_return / safe defaults
def test_validate_return_validators_cover_each_kind() -> None:
    assert validate_return("detector", "detect", [_det()]) is None
    assert validate_return("detector", "detect", ()) is None
    assert validate_return("detector", "detect", None) is not None
    assert validate_return("detector", "detect", [object()]) is not None
    assert validate_return("detector", "detect", [Detection("x", 0.5, (0.0, 0.0, 1.0))]) is not None
    bad_conf = SimpleNamespace(class_name="x", confidence="high", bbox=(0, 0, 1, 1))
    assert validate_return("detector", "detect", [bad_conf]) is not None
    assert validate_return("tracker", "track", [_det()]) is None

    verdict = VlmVerdict(True, 0.9, "ok", {})
    assert validate_return("vlm", "analyze", verdict) is None
    assert validate_return("vlm", "analyze", None) is not None
    assert validate_return("vlm", "analyze", SimpleNamespace(is_event=1)) is not None

    assert validate_return("pose", "estimate", None) is None
    assert validate_return("pose", "estimate", SimpleNamespace(score=0.5, is_fall=False)) is None
    assert validate_return("pose", "estimate", SimpleNamespace(score="x", is_fall=False)) is not None

    fa = FaceAssessment(faces=1, similarity=0.5)
    assert validate_return("face", "recognize", fa) is None
    assert validate_return("face", "recognize", None) is not None
    assert validate_return("face", "recognize", SimpleNamespace(known=False, similarity=0.1, faces=True)) is not None

    assert validate_return("notifier", "publish", True) is None
    assert validate_return("notifier", "publish", 1) is not None

    dec = NotifyDecision(deliver=False)
    assert validate_return("notify_policy", "decide", dec) is None
    assert validate_return("notify_policy", "decide", SimpleNamespace(deliver=True)) is not None
    assert validate_return("notify_policy", "flush_due", 2) is None
    assert validate_return("notify_policy", "flush_due", True) is not None
    assert validate_return("notify_policy", "describe", {"a": 1}) is None
    assert validate_return("notify_policy", "describe", []) is not None

    gate = FaceGateDecision(FaceDecision.KNOWN, passed=False)
    assert validate_return("face_gate", "decide", gate) is None
    assert validate_return("face_gate", "decide", SimpleNamespace(decision="bogus", passed=False)) is not None
    assert validate_return("face_gate", "decide", SimpleNamespace(decision="known", passed=1)) is not None

    assert validate_return("stream", "read", None) is None
    assert validate_return("stream", "read", SimpleNamespace(shape=(2, 2, 3))) is None
    assert validate_return("stream", "read", "jpeg") is not None
    assert validate_return("stream", "read", object()) is not None
    assert validate_return("stream", "health", {}) is None
    assert validate_return("stream", "health", 1) is not None
    assert validate_return("clip_encoder", "write", object()) is None  # 未配置校验器


def test_safe_defaults_for_all_kinds() -> None:
    assert safe_default_for("detector", "detect") == []
    assert safe_default_for("tracker", "track") == []
    v = safe_default_for("vlm", "analyze")
    assert isinstance(v, VlmVerdict) and v.error and v.error_class == "guard_open"
    assert safe_default_for("pose", "estimate") is None
    assert safe_default_for("pose", "estimate_all") == []
    f = safe_default_for("face", "recognize")
    assert isinstance(f, FaceAssessment) and f.faces == 0
    assert safe_default_for("notifier", "publish") is False
    g = safe_default_for("face_gate", "decide")
    assert g.decision == FaceDecision.UNCERTAIN and g.passed is False
    d = safe_default_for("notify_policy", "decide")
    assert d.deliver is True
    assert safe_default_for("notify_policy", "describe") == {}
    assert safe_default_for("notify_policy", "flush_due") == 0
    assert safe_default_for("stream", "read") is None
    assert safe_default_for("stream", "health") == {}
    assert safe_default_for("clip_encoder", "write") is None


# --------------------------------------------------------------------------- ComponentGuard
class _FlakyDetector:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = True
        self.result: Any = [_det()]

    def detect(self, frame: Any) -> Any:
        self.calls += 1
        if self.fail:
            raise RuntimeError("inference boom")
        return self.result

    def close(self) -> None:
        self.closed = True


def test_guard_counts_failures_and_opens_circuit_then_half_open_recovers() -> None:
    now = [0.0]
    inner = _FlakyDetector()
    guard = ComponentGuard(
        "detector", inner, name="flaky", failure_threshold=2, cooldown_s=10.0,
        clock=lambda: now[0],
    )
    # 属性代理与写入
    assert guard.calls == 0
    guard.fail = True
    assert inner.fail is True

    for _ in range(2):
        with pytest.raises(ComponentGuardError) as ei:
            guard.detect(object())
        assert ei.value.code == "exception" and isinstance(ei.value.original, RuntimeError)
    st = guard.stats()
    assert st["state"] == "open" and st["failures"] == 2 and st["consecutive_failures"] == 2

    # 熔断打开期间直接返回安全默认值，不再调用内层
    calls_before = inner.calls
    assert guard.detect(object()) == []
    assert inner.calls == calls_before
    assert guard.stats()["rejected"] == 1

    # 冷却后进入半开：成功则恢复
    now[0] = 10.0
    inner.fail = False
    assert guard.detect(object()) == [_det()]
    st = guard.stats()
    assert st["state"] == "closed" and st["failures"] == 2 and st["successes"] == 1

    # 再次失败 2 次 → 打开；冷却后半开探测失败 → 立即重新打开
    inner.fail = True
    for _ in range(2):
        with pytest.raises(ComponentGuardError):
            guard.detect(object())
    assert guard.stats()["state"] == "open"
    now[0] = 25.0
    with pytest.raises(ComponentGuardError):
        guard.detect(object())
    assert guard.stats()["state"] == "open"


def test_guard_return_violation_counts_as_failure_and_degrade() -> None:
    inner = _FlakyDetector()
    inner.fail = False
    inner.result = "not-a-list"
    guard = guard_component("detector", inner, name="bad_return", failure_threshold=1)
    with pytest.raises(ComponentGuardError) as ei:
        guard.detect(object())
    assert ei.value.code == "return_contract"
    st = guard.stats()
    assert st["violations"] == 1 and st["state"] == "open"
    # 打开后返回安全默认值并跳过校验/内层
    assert guard.detect(object()) == []


def test_guard_close_timeout_and_idempotence(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()

    class _SlowClose:
        def detect(self, frame: Any) -> list[Detection]:
            return []

        def close(self) -> None:
            release.wait(1.5)

    guard = ComponentGuard("detector", _SlowClose(), close_timeout_s=0.05)
    started = time.monotonic()
    guard.close()
    assert time.monotonic() - started < 1.0
    assert guard.stats()["close_result"] == "timeout"
    guard.close()  # 幂等，不重复调用
    release.set()

    class _BoomClose:
        def detect(self, frame: Any) -> list[Detection]:
            return []

        def close(self) -> None:
            raise RuntimeError("close boom")

    g2 = ComponentGuard("detector", _BoomClose())
    g2.close()
    assert g2.stats()["close_result"] == "ok"

    class _NoClose:
        def detect(self, frame: Any) -> list[Detection]:
            return []

    g3 = ComponentGuard("detector", _NoClose())
    g3.close()
    assert g3.stats()["close_result"] is None
    with pytest.raises(ValueError):
        ComponentGuard("detector", None)
    # 幂等 guard_component
    assert guard_component("detector", g3) is g3


# --------------------------------------------------------------------------- allowlist / source
class _FakeEp:
    def __init__(self, name: str, value: str = "mod:attr") -> None:
        self.name = name
        self.value = value
        self.dist = SimpleNamespace(
            metadata={"Name": "acme-pack"}, version="0.3"
        )

    def load(self) -> Any:
        return lambda settings: _GoodDetector()


def test_plugin_allowlist_filters_resolution_and_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = _FakeEp("detector.acme")
    monkeypatch.setattr(registry, "_all_entry_points", lambda: [ep])
    monkeypatch.setattr(registry, "_entry_points", lambda: [ep])
    monkeypatch.delenv("CAMWATCH_PLUGIN_ALLOWLIST", raising=False)

    assert registry.entry_point_allowed("detector.acme") is True
    assert "detector.acme" in [f"{p.name}" for p in registry._entry_points()]
    src = registry.component_source("detector", "acme")
    assert src["builtin"] is False and src["distribution"] == "acme-pack"
    assert src["version"] == "0.3" and src["module"] == "mod"
    assert registry.component_source("detector", "yolo")["builtin"] is True
    assert registry.component_source("detector", "missing")["distribution"] == ""

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "detector.*, incident.demo")
    assert registry.plugin_allowlist() == ["detector.*", "incident.demo"]
    assert registry.entry_point_allowed("detector.acme") is True
    assert registry.entry_point_allowed("notifier.acme") is False
    assert registry.entry_point_allowed("incident.demo") is True

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "notifier.acme")
    monkeypatch.setattr(registry, "_entry_points", lambda: [])
    with pytest.raises(LookupError) as ei:
        registry.resolve("detector", "acme")
    assert "CAMWATCH_PLUGIN_ALLOWLIST" in str(ei.value)

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "*")
    assert registry.entry_point_allowed("anything.at.all") is True


def test_event_entry_points_respect_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    eps = [_FakeEp("incident.demo"), _FakeEp("incident.other")]

    class _Meta:
        @staticmethod
        def entry_points(*, group: str) -> list[Any]:
            assert group == EVENT_ENTRY_POINT_GROUP
            return eps

    monkeypatch.setattr(events.importlib.metadata, "entry_points", _Meta.entry_points)
    monkeypatch.delenv("CAMWATCH_PLUGIN_ALLOWLIST", raising=False)
    assert [e.name for e in events.iter_event_entry_points()] == [
        "incident.demo", "incident.other"
    ]
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "incident.demo")
    assert [e.name for e in events.iter_event_entry_points()] == ["incident.demo"]


# --------------------------------------------------------------------------- EventBus stats
def test_event_bus_stats_sync_and_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = EventBus(handler_warn_s=0.0)
    seen: list[Any] = []

    def bad(_: Any) -> None:
        raise RuntimeError("boom")

    bus.subscribe("incident", lambda p: seen.append(p))
    bus.subscribe("incident", bad)
    bus.emit_incident(1)
    st = bus.stats()
    assert st["mode"] == "sync" and st["subscribers"] == 2
    assert st["handler_calls"] == 2 and st["handler_errors"] == 1
    assert "boom" in st["last_handler_error"] and st["avg_handler_ms"] >= 0.0
    assert seen == [1]

    qbus = EventBus(async_mode="queue", max_queue=2, handler_warn_s=0.0)
    import threading

    gate = threading.Event()
    done = threading.Event()
    qbus.subscribe("incident", lambda _p: (gate.wait(1.0), done.set()))
    for i in range(5):
        qbus.emit_incident(i)
    gate.set()
    assert done.wait(1.0)
    qst = qbus.stats()
    assert qst["mode"] == "queue" and qst["max_queue"] == 2
    assert qst["dropped"] >= 1 and qst["queue_depth"] >= 0
    qbus.close()
    assert qbus.stats()["closed"] is True


# --------------------------------------------------------------------------- build_state / health / CLI
def test_build_state_health_exposes_validation_guards_sources_and_event_bus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "detector.demo")
    monkeypatch.setenv("CAMWATCH_EVENT_BUS_MODE", "queue")
    monkeypatch.setenv("CAMWATCH_EVENT_BUS_MAX_QUEUE", "8")
    settings = _settings(tmp_path)
    state = build_state(settings)
    set_state(state)
    try:
        comp = state.component_status()
        assert comp["contract_version"] == "1.5"
        assert comp["validation"]["detector"]["ok"] is True
        assert comp["sources"]["detector"]["name"] == "stub"
        assert comp["guards"]["detector"]["kind"] == "detector"
        assert isinstance(state.detector, ComponentGuard)
        assert state.event_bus is not None and state.event_bus.mode == "queue"
        with TestClient(create_app(settings)) as client:
            data = client.get("/api/health").json()
        assert data["ok"] is True
        assert data["components"]["contract_version"] == "1.5"
        assert data["components"]["allowlist"] == ["detector.demo"]
        assert data["components"]["guards"]["detector"]["state"] == "closed"
        assert data["components"]["validation"]["detector"]["status"] == "ok"
        assert data["components"]["sources"]["vlm"]["builtin"] is True
        assert data["event_bus"]["mode"] == "queue"
        assert data["event_bus"]["max_queue"] == 8
        assert data["plugins"]["allowlist"] == ["detector.demo"]
    finally:
        state.shutdown()
        set_state(None)


def test_build_state_invalid_event_bus_mode_falls_back_to_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    monkeypatch.setenv("CAMWATCH_EVENT_BUS_MODE", "bogus")
    state = build_state(_settings(tmp_path))
    try:
        assert state.event_bus is not None and state.event_bus.mode == "sync"
        assert "event_bus" in state.event_subscriber_errors
    finally:
        state.shutdown()


def test_cli_check_plugin_prints_allowlist_source_and_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from camwatch import cli

    settings = _settings(tmp_path)
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "detector.acme")

    def _fake_preflight(kind: str, name: str, *, deep: bool = False, args: tuple[Any, ...] = ()) -> dict[str, Any]:
        return {
            "name": name, "compatible": True, "contract": "1.5", "reason": "",
            "source": {"builtin": False, "distribution": "acme-pack", "version": "0.3"},
            "validation": {"issues": [{"severity": "warning", "method": "detect",
                                       "message": "慢"}]},
        }

    monkeypatch.setattr(registry, "preflight", _fake_preflight)
    from camwatch import plugins as plugin_exports

    monkeypatch.setattr(plugin_exports, "COMPONENT_KINDS", ("detector",))
    lines: list[str] = []
    assert cli._check_plugins(settings, False, lines, deep=True) is True
    text = "\n".join(lines)
    assert "插件白名单: detector.acme" in text
    assert "来源=acme-pack 0.3" in text
    assert "[警告] detect: 慢" in text
