"""P1-4 通知策略扩展点验收：notify_policy（契约 1.3）装配、可观测、降级与卸载。

覆盖：
  1. 默认实现 default 已注册、契约 1.3、协议 runtime_checkable；
  2. 第三方策略经 CAMWATCH_NOTIFY_POLICY_IMPL 注入 PolicyNotifier：
     deliver=False 抑制且 evidence 带 reason；deliver=True 放行；
  3. 自定义 describe 字段并入 /api/status/notify；flush_due 透传；
  4. 契约不兼容在构造前拒绝并退回 default（component_errors 记录原因）；
  5. /api/health components 覆盖 10 类组件含 notify_policy；shutdown 调用 close()。

运行：
    cd app && .venv/bin/python -m pytest tests/test_notify_policy_plugin.py -q
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

from camwatch import registry
from camwatch.api.deps import build_state, set_state
from camwatch.config import Settings
from camwatch.models import Incident, NotificationPolicy
from camwatch.notify import DefaultNotifyPolicy, PolicyNotifier
from camwatch.plugins import COMPONENT_KINDS, NotifyDecision, NotifyPolicy


class RecordingNotifier:
    def __init__(self) -> None:
        self.published: list[Incident] = []

    def publish(self, incident: Incident) -> bool:
        self.published.append(incident)
        return True

    def close(self) -> None:
        pass


def _incident(**kw: Any) -> Incident:
    base: dict[str, Any] = dict(
        camera_id="cam1", rule_id="fall", incident_type="fall",
        severity="info", title="测试事件",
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
def use_impl(monkeypatch: pytest.MonkeyPatch):
    added: list[tuple[str, str]] = []

    def _use(kind: str, name: str, factory: Any) -> str:
        registry.register(kind, name, factory)
        added.append((kind.lower(), name.lower()))
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", name)
        monkeypatch.delenv("CAMWATCH_STUB", raising=False)
        return name

    yield _use
    for kind, name in added:
        registry._BUILTIN.get(kind, {}).pop(name, None)


def test_builtin_notify_policy_kind() -> None:
    assert registry.DEFAULT_IMPL["notify_policy"] == "default"
    assert "default" in registry.available("notify_policy")
    info = registry.preflight("notify_policy", "")
    assert info["compatible"] is True and info["contract"] == "1.5"
    assert "notify_policy" in COMPONENT_KINDS
    assert len(COMPONENT_KINDS) == 10
    assert isinstance(DefaultNotifyPolicy(), NotifyPolicy)


def test_custom_policy_decides_and_describes() -> None:
    """直接装配：自定义策略抑制 info、放行其它，并把自定义运行态并入 describe。"""
    calls: list[str] = []

    class DropInfoPolicy:
        camwatch_contract = "1.3"

        def __init__(self) -> None:
            self._publish: Any = None
            self.closed = 0

        def bind(self, publish: Any) -> None:
            self._publish = publish

        def decide(self, incident: Incident, policy: NotificationPolicy) -> NotifyDecision:
            calls.append(incident.severity)
            if incident.severity == "info":
                return NotifyDecision(
                    deliver=False, suppressed=True, reason="info_dropped"
                )
            return NotifyDecision(deliver=True)

        def flush_due(self, now_mono: float | None = None) -> int:
            return 0

        def describe(self, camera_id: str, policy: NotificationPolicy) -> dict[str, Any]:
            return {
                "quiet_now": False, "suppressed_today": 7, "dedup_window_s": 3.0,
                "custom_field": "ok",
            }

        def close(self) -> None:
            self.closed += 1

    engine = DropInfoPolicy()
    inner = RecordingNotifier()
    pol = NotificationPolicy(enabled=True)
    pn = PolicyNotifier(inner, lambda cid: pol, engine=engine)

    dropped = _incident(severity="info")
    assert pn.publish(dropped) is False
    assert dropped.evidence["notify_decision"] == {
        "quiet": False, "suppressed": True, "dedup_skipped": False,
        "group_count": 0, "reason": "info_dropped",
    }
    passed = _incident(severity="critical")
    assert pn.publish(passed) is True
    assert inner.published == [passed]
    assert pn.describe("cam1") == {
        "configured": True, "enabled": True, "quiet_now": False,
        "suppressed_today": 7, "dedup_window_s": 3.0, "custom_field": "ok",
    }
    assert pn.flush_due() == 0
    pn.close()
    assert engine.closed == 1 and inner.published == [passed]

    # 未配置策略 / enabled=False 时宿主直接透传，不调用自定义 decide
    calls.clear()
    pn_none = PolicyNotifier(RecordingNotifier(), lambda cid: None, engine=engine)
    assert pn_none.publish(_incident(severity="info")) is True
    pn_disabled = PolicyNotifier(
        RecordingNotifier(), lambda cid: NotificationPolicy(enabled=False), engine=engine
    )
    assert pn_disabled.publish(_incident(severity="info")) is True
    assert calls == []


def test_entrypoint_policy_assembled_and_health(use_impl: Any) -> None:
    closed: list[int] = []

    class AlwaysPassPolicy:
        def __init__(self, settings: Any) -> None:
            self.settings = settings

        def bind(self, publish: Any) -> None:
            self._publish = publish

        def decide(self, incident: Incident, policy: NotificationPolicy) -> NotifyDecision:
            return NotifyDecision(deliver=True, reason="always")

        def flush_due(self, now_mono: float | None = None) -> int:
            return 0

        def describe(self, camera_id: str, policy: NotificationPolicy) -> dict[str, Any]:
            return {"quiet_now": False, "suppressed_today": 0, "dedup_window_s": 0.0}

        def close(self) -> None:
            closed.append(1)

    use_impl("notify_policy", "__fake_policy__", lambda s: AlwaysPassPolicy(s))
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-policy-ep-"))
    state = build_state(_settings(tmp))
    set_state(state)
    try:
        assert "notify_policy" not in state.component_errors, state.component_errors
        comp = state.component_status()
        assert comp["impls"]["notify_policy"] == "__fake_policy__"
        assert comp["contracts"]["notify_policy"] == "1.5"
        assert comp["contract_version"] == "1.5"
        assert isinstance(state.notifier, PolicyNotifier)
        assert type(state.notifier._engine.inner).__name__ == "AlwaysPassPolicy"
        # 默认策略下 enabled 的 default_policy 会走引擎裁决；reason 来自自定义策略
        inc = _incident(severity="critical")
        state.notifier.publish(inc)
        assert inc.evidence["notify_decision"].get("reason") == "always"
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
    assert closed == [1], "shutdown 应调用策略 close()"


def test_incompatible_policy_rejected_and_falls_back(
    use_impl: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def build(settings: Any) -> Any:
        calls.append(1)
        return DefaultNotifyPolicy()

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_impl("notify_policy", "__policy_bad__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-policy-bad-"))
    state = build_state(_settings(tmp))
    try:
        assert calls == [], "契约不兼容时工厂体不得执行"
        assert "notify_policy" in state.component_errors
        assert "主版本不兼容" in state.component_errors["notify_policy"]
        comp = state.component_status()
        assert comp["impls"]["notify_policy"] == "default"
        assert comp["contracts"]["notify_policy"] == "1.5"
        assert type(state.notifier._engine.inner).__name__ == "DefaultNotifyPolicy"
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_constructor_error_falls_back_to_default(use_impl: Any) -> None:
    def build(settings: Any) -> Any:
        raise RuntimeError("策略初始化失败")

    use_impl("notify_policy", "__policy_boom__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-policy-boom-"))
    state = build_state(_settings(tmp))
    try:
        assert "notify_policy" in state.component_errors
        comp = state.component_status()
        assert comp["impls"]["notify_policy"] == "default"
        assert type(state.notifier._engine.inner).__name__ == "DefaultNotifyPolicy"
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
