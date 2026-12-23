"""通知层单元测试：MqttNotifier（假 paho）、PolicyNotifier 异常/降级分支、build_notifier。

不连接真实 MQTT broker：用假 paho 模块驱动客户端生命周期、回调、发布与关闭路径。
"""
from __future__ import annotations

import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from camwatch import notify as notify_mod
from camwatch.models import Incident
from camwatch.notify import (
    CompositeNotifier,
    MqttNotifier,
    NoopNotifier,
    PolicyNotifier,
    build_notifier,
    parse_notifier_impls,
)


def _incident() -> Incident:
    return Incident(
        camera_id="cam_1", space_id="sp", rule_id="fall", incident_type="fall",
        severity="high", title="测试事件", evidence={"confidence": 0.9},
    )


# --------------------------------------------------------------------------- MqttNotifier with fake paho
def _install_fake_paho(
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_fallback: bool = False,
    rc: int = 0,
    publish_exc: Exception | None = None,
    connect_exc: Exception | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"clients": [], "infos": []}

    class _Info:
        def __init__(self, rc_val: int) -> None:
            self.rc = rc_val
            self.waited: list[Any] = []

        def wait_for_publish(self, timeout: Any = None) -> None:
            self.waited.append(timeout)
            if publish_exc is not None:
                raise publish_exc

    class _Client:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if api_fallback and args:
                raise TypeError("unexpected positional args (1.x API)")
            self.args = args
            self.kwargs = kwargs
            self.creds: tuple[str, Any] | None = None
            self.connect_args: tuple[Any, ...] | None = None
            self.loop_started = 0
            self.loop_stopped = 0
            self.disconnected = 0
            self.published: list[tuple[str, str, int]] = []
            state["clients"].append(self)

        def username_pw_set(self, username: str, password: Any) -> None:
            self.creds = (username, password)

        def connect_async(self, host: str, port: int, keepalive: int) -> None:
            if connect_exc is not None:
                raise connect_exc
            self.connect_args = (host, port, keepalive)

        def loop_start(self) -> None:
            self.loop_started += 1

        def loop_stop(self) -> None:
            self.loop_stopped += 1
            if api_fallback:
                raise RuntimeError("stop failed")

        def disconnect(self) -> None:
            self.disconnected += 1

        def publish(self, topic: str, payload: str, qos: int = 0) -> _Info:
            self.published.append((topic, payload, qos))
            info = _Info(rc)
            state["infos"].append(info)
            return info

    class _CallbackAPIVersion:
        VERSION2 = object()

    paho = types.ModuleType("paho")
    mqtt_mod = types.ModuleType("paho.mqtt")
    client_mod = types.ModuleType("paho.mqtt.client")
    client_mod.Client = _Client  # type: ignore[attr-defined]
    client_mod.CallbackAPIVersion = _CallbackAPIVersion  # type: ignore[attr-defined]
    mqtt_mod.client = client_mod  # type: ignore[attr-defined]
    paho.mqtt = mqtt_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "paho", paho)
    monkeypatch.setitem(sys.modules, "paho.mqtt", mqtt_mod)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", client_mod)
    return state


def test_mqtt_notifier_lifecycle_publish_and_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _install_fake_paho(monkeypatch)
    n = MqttNotifier(
        "broker.local", 1883, topic_prefix="camwatch/incident/", qos=1,
        username="user", password="secret", client_id="cid-1", keepalive=15,
    )
    client = state["clients"][0]
    assert client.kwargs["client_id"] == "cid-1" and client.kwargs["clean_session"] is True
    assert client.creds == ("user", "secret")
    assert client.reconnect_on_failure is True
    assert n.topic_prefix == "camwatch/incident"

    n.start()
    assert client.connect_args == ("broker.local", 1883, 15)
    assert client.loop_started == 1

    # 连接/断开回调更新内部状态
    client.on_connect(client, None, None, "0")
    assert n._connected is True
    client.on_connect(client, None, None, "Connection accepted")
    assert n._connected is True
    client.on_connect(client, None, None, "Bad user name or password")
    assert n._connected is False
    client.on_disconnect(client, None, None)
    assert n._connected is False

    inc = _incident()
    assert n.publish(inc) is True
    topic, payload, qos = client.published[-1]
    assert topic == "camwatch/incident/cam_1/fall" and qos == 1 and "cam_1" in payload
    assert state["infos"][-1].waited == [2.0]

    n.close()
    assert client.loop_stop_raises if hasattr(client, "loop_stop_raises") else True
    assert client.loop_stopped == 1 and client.disconnected == 1
    # 关闭后 publish 返回 False，start 静默返回，二次 close 安全
    assert n.publish(inc) is False
    n.start()
    n.close()


def test_mqtt_notifier_error_paths(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # publish rc!=0 → False；wait_for_publish 抛异常 → 记日志 False
    state = _install_fake_paho(monkeypatch, rc=4)
    n = MqttNotifier("h", 1883)
    assert state["clients"][0].creds is None, "无用户名不应设置凭据"
    assert n.publish(_incident()) is False

    _install_fake_paho(monkeypatch, publish_exc=RuntimeError("timeout"))
    n2 = MqttNotifier("h", 1883)
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        assert n2.publish(_incident()) is False
    assert "MQTT 发布事件失败" in caplog.text

    # start：connect_async 失败只告警
    caplog.clear()
    _install_fake_paho(monkeypatch, connect_exc=OSError("refused"))
    n3 = MqttNotifier("h", 1883)
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        n3.start()
    assert "MQTT 启动失败" in caplog.text

    # 1.x API 回退：位置参数 TypeError → 退回 Client(client_id=...)
    state4 = _install_fake_paho(monkeypatch, api_fallback=True)
    n4 = MqttNotifier("h", 1883, client_id="old")
    c4 = state4["clients"][0]
    assert c4.args == () and c4.kwargs["client_id"] == "old"
    n4.close()  # loop_stop 抛错也被吞掉

    # paho 缺失 → 构造抛 RuntimeError（构建器会降级为 Noop）
    monkeypatch.setitem(sys.modules, "paho", None)
    monkeypatch.setitem(sys.modules, "paho.mqtt", None)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", None)
    with pytest.raises(RuntimeError, match="未安装 paho-mqtt"):
        MqttNotifier("h", 1883)


# --------------------------------------------------------------------------- PolicyNotifier
class _Policy:
    enabled = True
    dedup_window_s = 7.0


class _Decision:
    def __init__(self, deliver: bool) -> None:
        self.deliver = deliver

    def evidence(self) -> dict[str, Any]:
        return {"deliver": self.deliver, "kind": "fake"}


class _Inner:
    def __init__(self, result: bool = True, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[Any] = []
        self.closed = 0

    def publish(self, incident: Any) -> bool:
        self.calls.append(incident)
        if self.exc is not None:
            raise self.exc
        return self.result

    def close(self) -> None:
        self.closed += 1


class _Engine:
    def __init__(self, decision: Any = None, *, exc: Exception | None = None,
                 describe_exc: Exception | None = None,
                 close_exc: Exception | None = None, flush_ret: Any = 2) -> None:
        self.decision = decision
        self.exc = exc
        self.describe_exc = describe_exc
        self.close_exc = close_exc
        self.flush_ret = flush_ret
        self.bound: Any = None
        self.flushed: list[Any] = []
        self.closed = 0

    def bind(self, cb: Any) -> None:
        self.bound = cb

    def decide(self, incident: Any, policy: Any) -> Any:
        if self.exc is not None:
            raise self.exc
        return self.decision

    def describe(self, camera_id: str, policy: Any) -> dict[str, Any]:
        if self.describe_exc is not None:
            raise self.describe_exc
        return {"quiet_now": True, "suppressed_today": 3, "dedup_window_s": 9.0, "extra": "v"}

    def flush_due(self, now_mono: Any = None) -> Any:
        self.flushed.append(now_mono)
        return self.flush_ret

    def suppressed_count(self, camera_id: str) -> int:
        return 5

    def close(self) -> None:
        self.closed += 1
        if self.close_exc is not None:
            raise self.close_exc


class _NoBindEngine:
    """没有任何可选方法的引擎：bind/describe/flush/close/suppressed_count 均缺失。"""

    def decide(self, incident: Any, policy: Any) -> Any:
        return _Decision(True)


def test_policy_notifier_engine_without_optional_methods() -> None:
    inner = _Inner()
    pn = PolicyNotifier(inner, lambda cid: None, engine=_NoBindEngine(), default_policy=_Policy())
    # engine 缺少 describe → describe 回退默认字段（quiet_now False 等）
    d = pn.describe("cam")
    assert d["configured"] is False and d["enabled"] is True
    assert d["quiet_now"] is False and d["dedup_window_s"] == 7.0
    assert d["suppressed_today"] == 0
    # 缺失 flush / suppressed_count / close → 安全默认
    assert pn.flush_due() == 0
    assert pn.suppressed_count("cam") == 0
    assert pn.publish(_incident()) is True
    pn.close()
    assert inner.closed == 1

    # 无策略（get_policy 与 default_policy 都为空）→ 描述为禁用态、发布透传
    pn2 = PolicyNotifier(_Inner(), lambda cid: None, engine=_NoBindEngine())
    assert pn2.describe("cam") == {
        "configured": False, "enabled": False, "quiet_now": False,
        "suppressed_today": 0, "dedup_window_s": 0.0,
    }


def test_policy_notifier_decision_write_summary_and_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    inc = _incident()

    # deliver=True：发布成功 + 回写决策；db 回写异常被吞掉
    class _BadDb:
        def update_incident_notify_decision(self, iid: str, data: Any) -> None:
            raise RuntimeError("db locked")

    inner = _Inner(True)
    engine = _Engine(decision=_Decision(True))
    pn = PolicyNotifier(inner, lambda cid: None, db=_BadDb(), engine=engine, default_policy=_Policy())
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        assert pn.publish(inc) is True
    assert inc.evidence["notify_decision"] == {"deliver": True, "kind": "fake"}
    assert "通知决策回写失败" in caplog.text

    # deliver=False：不调用 inner，但仍写决策
    inner2 = _Inner(True)
    pn2 = PolicyNotifier(inner2, lambda cid: None, engine=_Engine(decision=_Decision(False)), default_policy=_Policy())
    inc2 = _incident()
    assert pn2.publish(inc2) is False
    assert inner2.calls == []
    assert inc2.evidence["notify_decision"]["deliver"] is False

    # decide 抛异常 → 降级透传；inner 再抛异常 → False
    pn3 = PolicyNotifier(_Inner(True), lambda cid: None, engine=_Engine(exc=ValueError("bad")), default_policy=_Policy())
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        assert pn3.publish(_incident()) is True
    assert "通知策略执行失败" in caplog.text
    pn4 = PolicyNotifier(
        _Inner(exc=RuntimeError("inner down")), lambda cid: None,
        engine=_Engine(exc=ValueError("bad")), default_policy=_Policy(),
    )
    assert pn4.publish(_incident()) is False

    # 摘要发布：inner 抛异常 → 记日志并返回 False；正常时返回结果
    engine_s = _Engine()
    inner_ok = _Inner(True)
    PolicyNotifier(inner_ok, lambda cid: None, engine=engine_s, default_policy=_Policy())
    assert engine_s.bound is not None and engine_s.bound(_incident()) is True

    engine_s2 = _Engine()
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        PolicyNotifier(_Inner(exc=RuntimeError("down")), lambda cid: None, engine=engine_s2)
    assert engine_s2.bound(_incident()) is False
    assert "通知摘要发布失败" in caplog.text

    # describe：引擎 describe 正常（含额外字段）与抛异常回退
    engine_d = _Engine()
    pn_d = PolicyNotifier(_Inner(), lambda cid: None, engine=engine_d, default_policy=_Policy())
    described = pn_d.describe("cam")
    assert described["quiet_now"] is True and described["suppressed_today"] == 3
    assert described["dedup_window_s"] == 9.0 and described["extra"] == "v"

    class _Cfg:
        enabled = True
        dedup_window_s = 0

    engine_bad = _Engine(describe_exc=RuntimeError("boom"))
    pn_bad = PolicyNotifier(_Inner(), lambda cid: None, engine=engine_bad, default_policy=_Cfg())
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        fb = pn_bad.describe("cam")
    assert fb["quiet_now"] is False and fb["suppressed_today"] == 5 and "通知策略运行态读取失败" in caplog.text

    # flush_due 透传引擎结果；close 引擎异常被吞但仍关闭 inner
    engine_f = _Engine(flush_ret=3)
    pn_f = PolicyNotifier(_Inner(), lambda cid: None, engine=engine_f)
    assert pn_f.flush_due(123.0) == 3 and engine_f.flushed == [123.0]
    inner_c = _Inner()
    engine_c = _Engine(close_exc=RuntimeError("close fail"))
    pn_c = PolicyNotifier(inner_c, lambda cid: None, engine=engine_c)
    with caplog.at_level(logging.WARNING, logger="camwatch.notify"):
        pn_c.close()
    assert engine_c.closed == 1 and inner_c.closed == 1
    assert "通知策略关闭失败" in caplog.text


# --------------------------------------------------------------------------- build_notifier / misc
def test_build_notifier_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = SimpleNamespace(mqtt_enabled=False)
    assert isinstance(build_notifier(disabled), NoopNotifier)

    _install_fake_paho(monkeypatch)
    settings = SimpleNamespace(
        mqtt_enabled=True, mqtt_host="broker", mqtt_port=1883, mqtt_topic_prefix="camwatch/incident",
        mqtt_qos=1, mqtt_username="u", mqtt_password="p",
    )
    built = build_notifier(settings)
    assert isinstance(built, MqttNotifier)
    built.close()

    # 装配失败（依赖缺失/构造异常）→ 降级 NoopNotifier
    monkeypatch.setattr(notify_mod, "MqttNotifier", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no paho")))
    assert isinstance(build_notifier(settings), NoopNotifier)


def test_parse_notifier_impls_and_composite() -> None:
    ok = SimpleNamespace(notifier_impl="", notifier_impls=" MQTT , demo ")
    assert parse_notifier_impls(ok) == ["mqtt", "demo"]
    assert parse_notifier_impls(SimpleNamespace(notifier_impl="x", notifier_impls="")) == []
    for kwargs, msg in (
        ({"notifier_impl": "a", "notifier_impls": "b"}, "互斥"),
        ({"notifier_impl": "", "notifier_impls": "a,,b"}, "空实现名"),
        ({"notifier_impl": "", "notifier_impls": "a,a"}, "重复"),
    ):
        with pytest.raises(notify_mod.NotifierConfigError, match=msg):
            parse_notifier_impls(SimpleNamespace(**kwargs))

    class _Bad:
        def __init__(self) -> None:
            self.closed = 0

        def publish(self, incident: Any) -> bool:
            raise RuntimeError("channel down")

        def close(self) -> None:
            self.closed += 1
            raise RuntimeError("close down")

    good = _Inner(True)
    comp = CompositeNotifier([_Bad(), good])  # type: ignore[list-item]
    assert comp.publish(_incident()) is True and len(good.calls) == 1
    comp.close()  # 单个通道关闭异常隔离开
    assert good.closed == 1
