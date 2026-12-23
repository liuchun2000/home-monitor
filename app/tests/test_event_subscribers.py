"""事件订阅扩展点验收（契约 1.4，1.5 仍兼容）：camwatch.events entry_points 发现、契约校验、隔离与可观测。

覆盖：
  1. `<event>.<name>` 入口值可为 handler（工厂属性或模块级声明契约、可选 camwatch_priority）；
  2. 契约不兼容 / 非可调用 / 导入失败 / 名称非法只记入 errors 并跳过，不影响其它订阅者；
  3. 未声明契约按 1.x 兼容处理并标记 "undeclared"；非整数 priority 按 0；
  4. probe_event_subscriber 不订阅、不执行 handler，供 --check 复用；
  5. build_state 接入：AppState.event_subscribers / event_subscriber_errors 与 /api/health
     的 plugins.event_subscribers / event_errors 可观测，事件确实派发到插件；
  6. CLI `_check_event_subscribers` 输出 [可用]/[不兼容] 并给出退出判定。
"""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.cli import _check_event_subscribers  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.events import (  # noqa: E402
    EVENT_ENTRY_POINT_GROUP,
    EventBus,
    discover_event_subscribers,
    iter_event_entry_points,
    probe_event_subscriber,
)

GOOD_EVENTS = '''
camwatch_contract = "1.2"

seen = []

def on_incident(incident):
    seen.append(("handler", getattr(incident, "id", incident)))

def on_high(incident):
    seen.append(("high", getattr(incident, "id", incident)))

def on_bad_priority(incident):
    seen.append(("badprio", getattr(incident, "id", incident)))

on_incident.camwatch_contract = "1.2"
on_incident.camwatch_priority = 10
on_high.camwatch_priority = 150
on_bad_priority.camwatch_priority = "high"
VALUE = 42
'''

BAD_CONTRACT_EVENTS = '''
camwatch_contract = "2.0"

def on_incident(incident):
    raise AssertionError("不兼容插件不应被调用")
'''

UNDECLARED_EVENTS = '''
seen = []

def on_incident(incident):
    seen.append(getattr(incident, "id", incident))
'''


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
def fake_events(monkeypatch: pytest.MonkeyPatch):
    """在临时目录生成假事件插件模块 + dist-info/entry_points.txt，并挂到 sys.path。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-events-"))
    monkeypatch.syspath_prepend(str(tmp))
    importlib.invalidate_caches()
    loaded_modules: list[str] = []

    def _add(dist: str, modules: dict[str, str], eps: list[str]) -> None:
        for name, source in modules.items():
            (tmp / f"{name}.py").write_text(source, encoding="utf-8")
            loaded_modules.append(name)
        d = tmp / f"{dist}.dist-info"
        d.mkdir(parents=True, exist_ok=True)
        (d / "entry_points.txt").write_text(
            f"[{EVENT_ENTRY_POINT_GROUP}]\n" + "\n".join(eps) + "\n", encoding="utf-8"
        )
        importlib.invalidate_caches()

    yield _add, tmp
    set_state(None)
    for name in loaded_modules:
        sys.modules.pop(name, None)
    shutil.rmtree(tmp, ignore_errors=True)


def test_entry_points_subscribed_with_priority_and_contract(fake_events: Any) -> None:
    add, _tmp = fake_events
    add(
        "evt_dist_a",
        {"evt_mod_a": GOOD_EVENTS},
        [
            "incident.good_a = evt_mod_a:on_incident",
            "incident.high_a = evt_mod_a:on_high",
        ],
    )
    bus = EventBus()
    loaded, errors = discover_event_subscribers(bus)
    assert errors == {}
    meta = {s.label: s for s in loaded}
    good = meta["incident.good_a"]
    assert good.contract == "1.2" and good.priority == 10
    assert good.as_dict() == {
        "event": "incident", "name": "good_a", "label": "incident.good_a",
        "priority": 10, "contract": "1.2",
    }
    high = meta["incident.high_a"]
    assert high.contract == "1.2", "handler 未声明时应回退读取所在模块的 camwatch_contract"
    assert high.priority == 150
    mod = importlib.import_module("evt_mod_a")
    bus.emit_incident(type("Inc", (), {"id": 7})())
    # priority 150 先于 10 执行
    assert mod.seen == [("high", 7), ("handler", 7)]


def test_bad_plugins_isolated_and_reported(fake_events: Any) -> None:
    add, _tmp = fake_events
    add(
        "evt_dist_b",
        {
            "evt_good_b": GOOD_EVENTS,
            "evt_bad_c_b": BAD_CONTRACT_EVENTS,
            "evt_und_b": UNDECLARED_EVENTS,
        },
        [
            "incident.good_b = evt_good_b:on_incident",
            "incident.bad_contract_b = evt_bad_c_b:on_incident",
            "incident.no_callable_b = evt_good_b:VALUE",
            "incident.missing_b = missing_camwatch_event_module_xyz:handler",
            "no_dot_name = evt_good_b:on_incident",
            "incident.undeclared_b = evt_und_b:on_incident",
            "incident.badprio_b = evt_good_b:on_bad_priority",
        ],
    )
    bus = EventBus()
    loaded, errors = discover_event_subscribers(bus)
    labels = {s.label for s in loaded}
    assert {"incident.good_b", "incident.undeclared_b", "incident.badprio_b"} <= labels
    assert "incident.bad_contract_b" in errors
    assert "主版本不兼容" in errors["incident.bad_contract_b"]
    assert "incident.no_callable_b" in errors and "可调用" in errors["incident.no_callable_b"]
    assert "incident.missing_b" in errors and "加载失败" in errors["incident.missing_b"]
    assert "no_dot_name" in errors and "<event>.<name>" in errors["no_dot_name"]
    assert "incident.good_b" not in errors and "incident.badprio_b" not in errors
    und = next(s for s in loaded if s.label == "incident.undeclared_b")
    assert und.contract is None and und.as_dict()["contract"] == "undeclared"
    badprio = next(s for s in loaded if s.label == "incident.badprio_b")
    assert badprio.priority == 0, "非整数 priority 应告警并按 0 处理"
    mod = importlib.import_module("evt_good_b")
    und_mod = importlib.import_module("evt_und_b")
    bus.emit_incident(type("Inc", (), {"id": 9})())
    assert ("handler", 9) in mod.seen
    assert und_mod.seen == [9]


def test_probe_does_not_subscribe_and_reports_fields(fake_events: Any) -> None:
    add, _tmp = fake_events
    add(
        "evt_dist_c",
        {"evt_mod_c": GOOD_EVENTS, "evt_bad_c": BAD_CONTRACT_EVENTS},
        [
            "incident.good_c = evt_mod_c:on_incident",
            "incident.bad_c = evt_bad_c:on_incident",
        ],
    )
    eps = {ep.name: ep for ep in iter_event_entry_points()}
    ok = probe_event_subscriber(eps["incident.good_c"])
    assert ok["compatible"] is True
    assert ok["label"] == "incident.good_c" and ok["contract"] == "1.2" and ok["priority"] == 10
    assert "handler" not in ok
    bad = probe_event_subscriber(eps["incident.bad_c"])
    assert bad["compatible"] is False and bad["contract"] == "2.0"
    assert "主版本不兼容" in bad["reason"]
    mod = importlib.import_module("evt_mod_c")
    assert mod.seen == [], "probe 不应订阅或执行 handler"


def test_cli_check_reports_event_subscribers(fake_events: Any) -> None:
    add, _tmp = fake_events
    add(
        "evt_dist_d",
        {"evt_mod_d": GOOD_EVENTS, "evt_bad_d": BAD_CONTRACT_EVENTS},
        [
            "incident.good_d = evt_mod_d:on_incident",
            "incident.bad_d = evt_bad_d:on_incident",
        ],
    )
    lines: list[str] = []
    assert _check_event_subscribers(lines) is False
    text = "\n".join(lines)
    assert f"事件订阅（{EVENT_ENTRY_POINT_GROUP}）:" in text
    assert "[可用] incident.good_d (契约 1.2，优先级 10)" in text
    assert "[不兼容] incident.bad_d (契约 2.0，优先级 0)" in text
    assert "主版本不兼容" in text


def test_cli_check_ok_when_only_compatible(fake_events: Any) -> None:
    add, _tmp = fake_events
    add(
        "evt_dist_f",
        {"evt_mod_f": GOOD_EVENTS},
        ["incident.good_f = evt_mod_f:on_incident"],
    )
    lines: list[str] = []
    assert _check_event_subscribers(lines) is True
    assert "[可用] incident.good_f (契约 1.2，优先级 10)" in "\n".join(lines)


def test_build_state_and_health_expose_event_subscribers(
    fake_events: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from camwatch.api.main import create_app

    monkeypatch.setenv("CAMWATCH_STUB", "1")
    add, tmp = fake_events
    add(
        "evt_dist_e",
        {"evt_mod_e": GOOD_EVENTS, "evt_bad_e": BAD_CONTRACT_EVENTS},
        [
            "incident.good_e = evt_mod_e:on_incident",
            "incident.bad_e = evt_bad_e:on_incident",
        ],
    )
    work = tmp / "work"
    work.mkdir()
    s = _settings(work)
    state = build_state(s)
    set_state(state)
    try:
        subs = {x["label"]: x for x in state.event_subscribers}
        assert subs["incident.good_e"]["contract"] == "1.2"
        assert subs["incident.good_e"]["priority"] == 10
        assert "incident.bad_e" in state.event_subscriber_errors
        client = TestClient(create_app(s))
        plugins = client.get("/api/health").json()["plugins"]
        h_subs = {x["label"]: x for x in plugins["event_subscribers"]}
        assert h_subs["incident.good_e"]["event"] == "incident"
        assert h_subs["incident.good_e"]["name"] == "good_e"
        assert "incident.bad_e" in plugins["event_errors"]
        assert plugins["errors"] == {}, "事件订阅错误不混入插件路由 errors"
        mod = importlib.import_module("evt_mod_e")
        state.event_bus.emit_incident(type("Inc", (), {"id": 3})())
        assert ("handler", 3) in mod.seen, "事件应经装配后的总线路由到插件订阅者"
    finally:
        state.shutdown()
        set_state(None)
