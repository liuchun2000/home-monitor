"""M7 Home Assistant 原生集成验收。

覆盖：配置默认值/env/校验与命名归一化、Discovery 主题与配置载荷（binary_sensor/event）、
传感器状态/属性与事件/通知载荷格式、HaNotifier（成功/HTTP 失败/异常/未配置 Noop/令牌不外泄）
与注册点 ``ha`` 通知实现、通知器包装链查找与健康默认段、HaDiscoveryService 生命周期
（will/LWT/连接启动/幂等/关闭离线/失败降级）、全量对齐与 retained 清理、事件总线
sensor/incident 实时推送（新传感器/新事件类型自动补配置/断开跳过/坏载荷兜底）、
无 SensorRepository/读取失败降级、发布失败计数、装配与 /api/health 的 home_assistant 段、
多通道 notifier 链与刷新路由（503/400/200）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.routes.ha import refresh_ha_discovery  # noqa: E402
from camwatch.api.routes.system import _health_payload  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.config_parts._ha import sanitize_ha_node_id  # noqa: E402
from camwatch.events import EventBus  # noqa: E402
from camwatch.ha import (  # noqa: E402
    HA_AVAILABILITY_OFFLINE,
    HA_AVAILABILITY_ONLINE,
    HaDiscoveryService,
    HaNotifier,
    availability_topic,
    build_event_discovery,
    build_ha_notifier,
    build_sensor_discovery,
    entity_object_id,
    event_discovery_topic,
    find_ha_notifier,
    format_notify_payload,
    ha_device,
    ha_discovery_stats,
    ha_notifier_stats,
    incident_event_payload,
    incident_state_topic,
    sensor_discovery_topic,
    sensor_state_payloads,
    sensor_state_topics,
    split_service_name,
    topic_token,
)
from camwatch.models import (  # noqa: E402
    SENSOR_EVENT,
    EventRule,
    Incident,
    SensorState,
    Space,
    TriggerMode,
)
from camwatch.notify import CompositeNotifier, NoopNotifier, PolicyNotifier  # noqa: E402
from camwatch.registry import available, build_component_info  # noqa: E402
from camwatch.sensors import SENSOR_REPO_METHODS  # noqa: E402
from camwatch.storage import Database  # noqa: E402

_SQUARE = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]
_ENV_KEYS = (
    "CAMWATCH_HA_DISCOVERY_ENABLED",
    "CAMWATCH_HA_DISCOVERY_PREFIX",
    "CAMWATCH_HA_NODE_ID",
    "CAMWATCH_HA_URL",
    "CAMWATCH_HA_TOKEN",
    "CAMWATCH_HA_NOTIFY_SERVICE",
    "CAMWATCH_HA_NOTIFY_TIMEOUT_S",
)


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "ha.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
        pet_monitor_enabled=False, sensor_mqtt_enabled=False,
    )
    base.update(kw)
    return Settings(**base)


def _seed(tmp: Path, *, sensors: tuple[tuple[str, str], ...] = ()) -> SimpleNamespace:
    """临时库：一个空间 + 一条 window_open 规则 + 可选（kind, state）传感器状态。"""
    db = Database(str(tmp / "ha.db"))
    space = db.save_space(Space(name="卫生间"))
    rule = EventRule(
        id="window_open", name="窗户未关", trigger_mode=TriggerMode.SCHEDULE,
        idle_interval_s=0.05, window_s=0.0, vlm_max_frames=1,
        cooldown_s=0.0, confidence_threshold=0.5, save_evidence=False,
    )
    db.save_rule(rule)
    for idx, (kind, state) in enumerate(sensors):
        db.save_sensor_state(SensorState(
            space_id=space.id, sensor_id=f"s{idx + 1}", kind=kind, state=state,
            source="http", last_ts="2026-12-24T00:00:00+08:00",
        ))
    return SimpleNamespace(db=db, space=space, rule=rule)


class _FakeInfo:
    def __init__(self, rc: int = 0) -> None:
        self.rc = rc
        self.wait_calls: list[Any] = []

    def wait_for_publish(self, timeout: Any = None) -> None:
        self.wait_calls.append(timeout)


class _FakeHaClient:
    """模拟 paho 发布客户端：记录 will/连接/发布，可注入失败。"""

    def __init__(self) -> None:
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.will: tuple[str, str, int, bool] | None = None
        self.connections: list[tuple[str, int, int]] = []
        self.published: list[tuple[str, Any, int, bool, _FakeInfo]] = []
        self.started = 0
        self.stopped = 0
        self.disconnected = 0
        self.publish_error: Exception | None = None
        self.rc = 0

    def will_set(self, topic: str, payload: str = "", qos: int = 0, retain: bool = False) -> None:
        self.will = (topic, payload, qos, retain)

    def connect_async(self, host: str, port: int, keepalive: int) -> None:
        self.connections.append((host, port, keepalive))

    def loop_start(self) -> None:
        self.started += 1

    def loop_stop(self) -> None:
        self.stopped += 1

    def disconnect(self) -> None:
        self.disconnected += 1

    def publish(
        self, topic: str, payload: Any = None, qos: int = 0, retain: bool = False
    ) -> _FakeInfo:
        if self.publish_error is not None:
            raise self.publish_error
        info = _FakeInfo(self.rc)
        self.published.append((topic, payload, qos, retain, info))
        return info

    def fire_connect(self, rc: int = 0) -> None:
        self.on_connect(self, None, None, rc)

    def fire_disconnect(self) -> None:
        self.on_disconnect(self, None)

    def payload_for(self, topic: str) -> Any:
        for item_topic, payload, _qos, _retain, _info in reversed(self.published):
            if item_topic == topic:
                return payload
        return None

    def topics(self) -> list[str]:
        return [item[0] for item in self.published]


def _incident(**kw: Any) -> Incident:
    base: dict[str, Any] = dict(
        camera_id="cam-1", space_id="sp-1", rule_id="fall", incident_type="fall",
        severity="critical", title="有人摔倒", detail="画面中有人倒地",
        ts="2026-12-24T10:00:00+08:00", save_evidence=False,
    )
    base.update(kw)
    return Incident(**base)


def _ok_poster(status: int = 200) -> tuple[Any, list[tuple[Any, ...]]]:
    calls: list[tuple[Any, ...]] = []

    def poster(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> Any:
        calls.append((url, headers, payload, timeout))
        return SimpleNamespace(status_code=status)

    return poster, calls


# --------------------------------------------------------------------------- 配置
def test_ha_config_defaults_env_and_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    s = _settings(tmp_path)
    assert s.ha_discovery_enabled is False
    assert s.ha_discovery_prefix == "homeassistant"
    assert s.ha_node_id == "camwatch"
    assert s.ha_url == "" and s.ha_token == ""
    assert s.ha_notify_service == "persistent_notification.create"
    assert s.ha_notify_timeout_s == 5.0

    monkeypatch.setenv("CAMWATCH_HA_DISCOVERY_ENABLED", "1")
    monkeypatch.setenv("CAMWATCH_HA_DISCOVERY_PREFIX", " /ha/ ")
    monkeypatch.setenv("CAMWATCH_HA_NODE_ID", " My HA Node! ")
    monkeypatch.setenv("CAMWATCH_HA_URL", "http://ha.local:8123/ ")
    monkeypatch.setenv("CAMWATCH_HA_TOKEN", "  secret-token  ")
    monkeypatch.setenv("CAMWATCH_HA_NOTIFY_SERVICE", "notify/mobile_app_phone")
    monkeypatch.setenv("CAMWATCH_HA_NOTIFY_TIMEOUT_S", "2.5")
    s2 = _settings(tmp_path)
    assert s2.ha_discovery_enabled is True
    assert s2.ha_discovery_prefix == "ha"
    assert s2.ha_node_id == "my_ha_node"
    assert s2.ha_url == "http://ha.local:8123" and s2.ha_token == "secret-token"
    assert s2.ha_notify_service == "notify.mobile_app_phone"
    assert s2.ha_notify_timeout_s == 2.5

    # 归一化兜底与非法值校验
    assert sanitize_ha_node_id(" ") == "camwatch"
    assert sanitize_ha_node_id("Cam Watch_1") == "cam_watch_1"
    s3 = _settings(tmp_path, ha_discovery_prefix=" /// ", ha_node_id="!!!")
    assert s3.ha_discovery_prefix == "homeassistant" and s3.ha_node_id == "camwatch"
    with pytest.raises(Exception):
        _settings(tmp_path, ha_notify_service="bogus")
    with pytest.raises(Exception):
        _settings(tmp_path, ha_notify_timeout_s=0.1)
    with pytest.raises(Exception):
        _settings(tmp_path, ha_notify_timeout_s=99)


# --------------------------------------------------------------------------- 载荷
def test_ha_topics_and_discovery_payloads() -> None:
    assert topic_token(" Space A/B! ") == "space_a_b"
    assert topic_token("") == "unknown"
    assert entity_object_id("camwatch", "sensor", "Sp 1", "Leak-1") == "camwatch_sensor_sp_1_leak_1"
    assert availability_topic("camwatch") == "camwatch/ha/camwatch/availability"
    state_topic, attr_topic = sensor_state_topics("camwatch", "sp-1", "leak-1")
    assert state_topic == "camwatch/ha/camwatch/sensor/sp-1/leak-1/state"
    assert attr_topic == "camwatch/ha/camwatch/sensor/sp-1/leak-1/attributes"
    assert incident_state_topic("camwatch") == "camwatch/ha/camwatch/incident/state"
    assert sensor_discovery_topic("homeassistant", "camwatch", "sp", "leak") == (
        "homeassistant/binary_sensor/camwatch/camwatch_sensor_sp_leak/config"
    )
    assert event_discovery_topic("homeassistant", "camwatch") == (
        "homeassistant/event/camwatch/camwatch_incident/config"
    )
    device = ha_device("camwatch")
    assert device["name"] == "camwatch" and device["identifiers"] and device["sw_version"]

    wet = SensorState(space_id="sp", sensor_id="leak-1", kind="water_leak", state="wet")
    topic, cfg = build_sensor_discovery("homeassistant", "camwatch", wet, space_name="卫生间")
    assert topic == "homeassistant/binary_sensor/camwatch/camwatch_sensor_sp_leak_1/config"
    assert cfg["device_class"] == "moisture"
    assert "卫生间" in cfg["name"] and "漏水" in cfg["name"] and "leak-1" in cfg["name"]
    assert cfg["state_topic"] == state_topic.replace("sp-1", "sp").replace("leak-1", "leak-1")
    assert cfg["json_attributes_topic"].endswith("/attributes")
    assert cfg["availability_topic"] == availability_topic("camwatch")
    assert cfg["payload_available"] == HA_AVAILABILITY_ONLINE
    assert cfg["payload_not_available"] == HA_AVAILABILITY_OFFLINE
    assert cfg["unique_id"] == cfg["object_id"]

    window = SensorState(space_id="sp", sensor_id="w1", kind="window", state="closed")
    _t, cfg_w = build_sensor_discovery("homeassistant", "camwatch", window)
    assert cfg_w["device_class"] == "window" and cfg_w["name"] == "门窗 w1"
    other = {"space_id": "sp", "sensor_id": "x", "kind": "smoke_alarm", "state": "dry"}
    _t, cfg_other = build_sensor_discovery("homeassistant", "camwatch", other)
    assert cfg_other["device_class"] == "window"

    ev_topic, ev_cfg = build_event_discovery("homeassistant", "camwatch", ["fall", "window_open"])
    assert ev_topic == event_discovery_topic("homeassistant", "camwatch")
    assert ev_cfg["event_types"] == ["fall", "window_open"]
    assert ev_cfg["state_topic"] == incident_state_topic("camwatch")
    assert ev_cfg["availability_topic"] == availability_topic("camwatch")


def test_ha_entity_payloads_and_notify_format() -> None:
    wet = SensorState(space_id="sp", sensor_id="leak-1", kind="water_leak", state="wet", source="mqtt")
    on_payload, attrs_raw = sensor_state_payloads(wet)
    assert on_payload == "ON"
    attrs = json.loads(attrs_raw)
    assert attrs["active"] is True and attrs["kind"] == "water_leak"
    assert attrs["state"] == "wet" and attrs["space_id"] == "sp" and attrs["ts"] == wet.last_ts
    bus_payload = {
        "space_id": "sp", "sensor_id": "w1", "kind": "window", "state": "closed",
        "active": False, "zone_id": "", "source": "http", "ts": "2026-12-24T10:00:00+08:00",
    }
    off_payload, attrs2 = sensor_state_payloads(bus_payload)
    assert off_payload == "OFF" and json.loads(attrs2)["ts"] == "2026-12-24T10:00:00+08:00"

    inc = _incident()
    assert json.loads(incident_event_payload(inc)) == {"event_type": "fall"}
    # 事件缺 incident_type 时回退 rule_id；都缺为 incident
    assert json.loads(incident_event_payload(SimpleNamespace(incident_type="", rule_id="x"))) == {
        "event_type": "x"
    }
    assert json.loads(incident_event_payload(SimpleNamespace())) == {"event_type": "incident"}

    note = format_notify_payload(inc)
    assert note["title"] == "camwatch · 有人摔倒"
    assert "类型: fall" in note["message"] and "摄像头: cam-1（空间: sp-1）" in note["message"]
    assert "级别: critical" in note["message"] and "时间: 2026-12-24T10:00:00+08:00" in note["message"]
    assert "说明: 画面中有人倒地" in note["message"]
    short = format_notify_payload(SimpleNamespace(
        title="", incident_type="water_leak", detail="x" * 400, ts="", severity="",
        camera_id="", space_id="",
    ))
    assert short["title"] == "camwatch · water_leak"
    assert "类型: water_leak" in short["message"] and "级别: -" in short["message"]
    assert "时间:" not in short["message"]
    assert len(short["message"].split("说明: ", 1)[1]) == 300
    assert split_service_name("notify.mobile_app") == ("notify", "mobile_app")
    assert split_service_name("notify/mobile_app") == ("notify", "mobile_app")
    assert split_service_name("bad") == ("persistent_notification", "create")


# --------------------------------------------------------------------------- HaNotifier
def test_ha_notifier_publish_success_failure_and_factory() -> None:
    inc = _incident()
    ok_poster, calls = _ok_poster(200)
    notifier = HaNotifier(
        "http://ha.local:8123/", "secret-token", service="notify.mobile_app_phone",
        timeout_s=2.0, poster=ok_poster,
    )
    assert notifier.enabled is True
    assert notifier.publish(inc) is True
    url, headers, payload, timeout = calls[0]
    assert url == "http://ha.local:8123/api/services/notify/mobile_app_phone"
    assert headers["Authorization"] == "Bearer secret-token"
    assert headers["Content-Type"] == "application/json"
    assert payload["title"] == "camwatch · 有人摔倒" and timeout == 2.0
    stats = notifier.stats()
    assert stats["enabled"] is True and stats["published"] == 1 and stats["failed"] == 0
    assert stats["last_ok_ts"] and stats["service"] == "notify.mobile_app_phone"
    assert "secret-token" not in json.dumps(stats, ensure_ascii=False)
    assert notifier.service_url().endswith("/api/services/notify/mobile_app_phone")

    # 非 2xx：失败计数 + last_error，不抛
    bad_poster, _ = _ok_poster(500)
    bad = HaNotifier("http://ha.local:8123", "tok", poster=bad_poster)
    assert bad.publish(inc) is False
    st_bad = bad.stats()
    assert st_bad["published"] == 0 and st_bad["failed"] == 1
    assert "HTTP 500" in st_bad["last_error"]
    assert "tok" not in st_bad["last_error"]

    def raising(*_args: Any) -> Any:
        raise RuntimeError("connection refused")

    err = HaNotifier("http://ha.local:8123", "tok", poster=raising)
    assert err.publish(inc) is False
    assert err.stats()["failed"] == 1 and "connection refused" in err.stats()["last_error"]

    disabled = HaNotifier("", "tok")
    assert disabled.enabled is False and disabled.publish(inc) is False
    assert "未配置" in disabled.stats()["last_error"]
    disabled.close()

    # 构建工厂：未配置 URL/TOKEN 时返回 Noop；配置齐全返回 HaNotifier
    assert isinstance(build_ha_notifier(SimpleNamespace(ha_url="", ha_token="x")), NoopNotifier)
    assert isinstance(build_ha_notifier(SimpleNamespace(ha_url="http://ha", ha_token="")), NoopNotifier)
    built = build_ha_notifier(SimpleNamespace(
        ha_url="http://ha:8123", ha_token="tok", ha_notify_service="notify.x",
        ha_notify_timeout_s=3.0,
    ))
    assert isinstance(built, HaNotifier) and built.service == "notify.x" and built.timeout_s == 3.0

    # 注册点：内置 notifier 实现 ha 可经 build_component_info 解析
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-ha-reg-"))
    try:
        s = _settings(tmp, ha_url="http://ha:8123", ha_token="tok", ha_notify_service="notify.x")
        assert {"mqtt", "ha"} <= set(available("notifier"))
        comp, declared, resolved = build_component_info("notifier", "ha", s, default="mqtt")
        assert resolved == "ha" and declared == "1.5" and isinstance(comp, HaNotifier)
        assert comp.service == "notify.x"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _Wrap:
    def __init__(self, inner: Any = None, members: list[Any] | None = None) -> None:
        if inner is not None:
            self._inner = inner
        if members is not None:
            self.members = members


def test_ha_notifier_chain_lookup_and_health_defaults(tmp_path: Path) -> None:
    ha = HaNotifier("http://ha:8123", "tok", service="notify.x", poster=_ok_poster(200)[0])
    assert find_ha_notifier(ha) is ha
    chained = _Wrap(inner=_Wrap(inner=CompositeNotifier([NoopNotifier(), ha])))
    assert find_ha_notifier(chained) is ha
    cycle = _Wrap()
    cycle._inner = cycle
    assert find_ha_notifier(cycle) is None
    assert find_ha_notifier(None) is None

    s = _settings(tmp_path, ha_url="http://ha:8123", ha_token="tok", ha_notify_service="notify.x")
    wrapped = PolicyNotifier(ha, lambda _cid: None)
    stats = ha_notifier_stats(wrapped, s)
    assert stats["enabled"] is True and stats["url_configured"] is True
    assert stats["token_configured"] is True and stats["service"] == "notify.x"
    fallback = ha_notifier_stats(NoopNotifier(), s)
    assert fallback["enabled"] is False and fallback["url_configured"] is True
    assert fallback["published"] == 0
    assert ha_notifier_stats(None)["enabled"] is False

    disc = ha_discovery_stats(s)
    assert disc["enabled"] is False and disc["running"] is False
    assert disc["prefix"] == "homeassistant" and disc["node_id"] == "camwatch"
    assert disc["availability_topic"] == "camwatch/ha/camwatch/availability"
    enabled = ha_discovery_stats(_settings(tmp_path, ha_discovery_enabled=True, ha_discovery_prefix="/x/"))
    assert enabled["enabled"] is True and enabled["prefix"] == "x"


# --------------------------------------------------------------------------- Discovery 服务
def test_ha_discovery_lifecycle_snapshot_refresh_and_prune(tmp_path: Path) -> None:
    env = _seed(tmp_path, sensors=(("water_leak", "wet"), ("window", "closed")))
    try:
        s = _settings(tmp_path, ha_discovery_enabled=True, mqtt_host="broker", mqtt_port=1884)
        fake = _FakeHaClient()
        svc = HaDiscoveryService(s, env.db, notifier=None, client=fake)
        # 未启动：refresh 报未连接；stats 默认结构
        before = svc.refresh()
        assert before["ok"] is False and before["enabled"] is True and before["states"] == 0
        st0 = svc.stats()
        assert st0["discovery"]["running"] is False and st0["discovery"]["connected"] is False
        assert st0["discovery"]["entities"] == 0 and st0["notify"]["enabled"] is False

        svc.start()
        assert fake.will == (
            availability_topic("camwatch"), HA_AVAILABILITY_OFFLINE, 1, True,
        )
        assert fake.connections == [("broker", 1884, 30)] and fake.started == 1
        st1 = svc.stats()["discovery"]
        assert st1["running"] is True and st1["connected"] is False
        svc.start()  # 幂等：不重复连接
        assert fake.started == 1 and len(fake.connections) == 1

        fake.fire_connect(0)
        assert svc.stats()["discovery"]["connected"] is True
        assert fake.payload_for(availability_topic("camwatch")) == HA_AVAILABILITY_ONLINE
        # 两个传感器 config + 状态/属性 + 事件 config；全部 retained qos1
        assert all(item[2] == 1 and item[3] is True for item in fake.published)
        for state in env.db.list_sensor_states():
            topic = sensor_discovery_topic("homeassistant", "camwatch", state.space_id, state.sensor_id)
            cfg = json.loads(fake.payload_for(topic))
            assert cfg["device_class"] == ("moisture" if state.kind == "water_leak" else "window")
            assert "卫生间" in cfg["name"]
            state_topic, attr_topic = sensor_state_topics("camwatch", state.space_id, state.sensor_id)
            assert fake.payload_for(state_topic) == ("ON" if state.active else "OFF")
            attrs = json.loads(fake.payload_for(attr_topic))
            assert attrs["sensor_id"] == state.sensor_id and attrs["active"] is state.active
        ev_cfg = json.loads(fake.payload_for(event_discovery_topic("homeassistant", "camwatch")))
        assert ev_cfg["event_types"] == [
            "fall", "stranger", "pet_appear", "water_leak", "window_open",
        ]
        st2 = svc.stats()["discovery"]
        assert st2["entities"] == 3 and st2["published"] > 0 and st2["errors"] == 0

        # 手动 refresh 全量重发
        count_before = len(fake.published)
        out = svc.refresh()
        assert out["ok"] is True and out["entities"] == 3 and out["states"] == 2
        assert out["published_states"] == 2 and out["removed"] == 0
        assert len(fake.published) > count_before

        # 删除一个传感器 + 新增一个：refresh 清理旧 retained（config/state/attributes 三主题）
        states = env.db.list_sensor_states()
        old = next(x for x in states if x.sensor_id == "s1")
        env.db.delete_sensor_state(old.space_id, old.sensor_id)
        env.db.save_sensor_state(SensorState(
            space_id=env.space.id, sensor_id="s3", kind="water_leak", state="dry", source="http",
        ))
        out2 = svc.refresh()
        assert out2["ok"] is True and out2["entities"] == 3 and out2["removed"] == 3
        old_cfg = sensor_discovery_topic("homeassistant", "camwatch", old.space_id, old.sensor_id)
        old_state, old_attr = sensor_state_topics("camwatch", old.space_id, old.sensor_id)
        for topic in (old_cfg, old_state, old_attr):
            assert fake.payload_for(topic) == ""
        assert json.loads(fake.payload_for(sensor_discovery_topic(
            "homeassistant", "camwatch", env.space.id, "s3",
        )))["device_class"] == "moisture"
        assert svc.stats()["discovery"]["entities"] == 3

        svc.close()
        assert fake.payload_for(availability_topic("camwatch")) == HA_AVAILABILITY_OFFLINE
        assert fake.stopped == 1 and fake.disconnected == 1
        closed = svc.stats()["discovery"]
        assert closed["running"] is False and closed["connected"] is False
        svc.close()  # 幂等：不再 stop/disconnect
        assert fake.stopped == 1 and fake.disconnected == 1
    finally:
        env.db.close()


def test_ha_discovery_bus_events_auto_config_and_disconnect(tmp_path: Path) -> None:
    env = _seed(tmp_path)
    bus = EventBus()
    fake = _FakeHaClient()
    s = _settings(tmp_path, ha_discovery_enabled=True)
    svc = HaDiscoveryService(s, env.db, bus, client=fake)
    try:
        svc.start()
        fake.fire_connect(0)
        # 初始无传感器：只有事件实体 config
        assert svc.stats()["discovery"]["entities"] == 1

        # 首个 sensor 事件：自动补发 binary_sensor 配置 + 状态/属性
        first = {
            "space_id": env.space.id, "sensor_id": "new-1", "kind": "window", "state": "open",
            "active": True, "zone_id": "", "source": "http", "ts": "2026-12-24T11:00:00+08:00",
        }
        bus.emit(SENSOR_EVENT, first)
        cfg_topic = sensor_discovery_topic("homeassistant", "camwatch", env.space.id, "new-1")
        assert json.loads(fake.payload_for(cfg_topic))["device_class"] == "window"
        state_topic, attr_topic = sensor_state_topics("camwatch", env.space.id, "new-1")
        assert fake.payload_for(state_topic) == "ON"
        assert json.loads(fake.payload_for(attr_topic))["state"] == "open"
        assert svc.stats()["discovery"]["entities"] == 2

        # 已配置传感器：不再重发 config，仅更新状态 OFF
        fake.published.clear()
        bus.emit(SENSOR_EVENT, {**first, "state": "closed", "active": False})
        assert cfg_topic not in fake.topics()
        assert fake.payload_for(state_topic) == "OFF"
        # 坏载荷/缺字段静默忽略，不抛入总线
        bus.emit(SENSOR_EVENT, "not-a-mapping")
        bus.emit(SENSOR_EVENT, {"space_id": "", "sensor_id": "x"})
        assert fake.published == [] or fake.payload_for(state_topic) == "OFF"

        # incident 事件：同类型只发状态（不重发 config）；新类型才补发 event_types 配置
        fake.published.clear()
        ev_topic = event_discovery_topic("homeassistant", "camwatch")
        ev_state = incident_state_topic("camwatch")
        bus.emit("incident", _incident(incident_type="window_open", rule_id="window_open"))
        assert json.loads(fake.payload_for(ev_state)) == {"event_type": "window_open"}
        assert fake.payload_for(ev_topic) is None
        fake.published.clear()
        bus.emit("incident", _incident(incident_type="intruder", rule_id="custom"))
        assert json.loads(fake.payload_for(ev_state)) == {"event_type": "intruder"}
        updated = json.loads(fake.payload_for(ev_topic))
        assert updated["event_types"] == [
            "fall", "stranger", "pet_appear", "water_leak", "window_open", "intruder",
        ]
        assert svc.stats()["discovery"]["errors"] == 0

        # 断开：事件不再发布；重连后全量对齐
        fake.fire_disconnect()
        assert svc.stats()["discovery"]["connected"] is False
        fake.published.clear()
        bus.emit(SENSOR_EVENT, {**first, "sensor_id": "off-1"})
        bus.emit("incident", _incident(incident_type="fall"))
        assert fake.published == []
        fake.fire_connect(0)
        assert fake.payload_for(availability_topic("camwatch")) == HA_AVAILABILITY_ONLINE
        assert sensor_discovery_topic("homeassistant", "camwatch", env.space.id, "new-1") in fake.topics()

        # 连接失败（非 0 reason）：不发布
        fake.published.clear()
        fake.fire_connect(5)
        assert svc.stats()["discovery"]["connected"] is False and fake.published == []

        svc.close()
        # 关闭后退订：总线事件不再发布；再次关闭幂等
        fake.published.clear()
        bus.emit(SENSOR_EVENT, first)
        assert fake.published == []
        stopped, disconnected = fake.stopped, fake.disconnected
        svc.close()
        assert fake.stopped == stopped and fake.disconnected == disconnected
    finally:
        bus.close()
        env.db.close()


def test_ha_discovery_disabled_start_failure_and_publish_errors(tmp_path: Path) -> None:
    env = _seed(tmp_path, sensors=(("water_leak", "wet"),))
    try:
        # 未启用：start/refresh 不动客户端
        fake = _FakeHaClient()
        disabled = HaDiscoveryService(_settings(tmp_path), env.db, client=fake)
        disabled.start()
        assert fake.connections == [] and fake.will is None and fake.started == 0
        out = disabled.refresh()
        assert out["ok"] is False and out["enabled"] is False and "未启用" in out["error"]
        disabled.close()
        assert fake.stopped == 0 and fake.disconnected == 0

        # client_factory 抛错：记录 last_error，保持未运行
        def boom() -> Any:
            raise RuntimeError("paho missing")

        s = _settings(tmp_path, ha_discovery_enabled=True)
        failed = HaDiscoveryService(s, env.db, client_factory=boom)
        failed.start()
        st = failed.stats()["discovery"]
        assert st["running"] is False and st["errors"] == 1 and "启动失败" in st["last_error"]
        bad_refresh = failed.refresh()
        assert bad_refresh["ok"] is False and "启动失败" in bad_refresh["error"]
        failed.close()

        # 发布异常 / rc 非 0：计数并保留 last_error，不抛
        raising = _FakeHaClient()
        raising.publish_error = RuntimeError("broker down")
        svc = HaDiscoveryService(s, env.db, client=raising)
        svc.start()
        raising.fire_connect(0)
        st2 = svc.stats()["discovery"]
        assert st2["errors"] >= 1 and "broker down" in st2["last_error"]
        assert st2["published"] == 0 and st2["entities"] == 0
        svc.close()

        bad_rc = _FakeHaClient()
        bad_rc.rc = 1
        svc2 = HaDiscoveryService(s, env.db, client=bad_rc)
        svc2.start()
        bad_rc.fire_connect(0)
        st3 = svc2.stats()["discovery"]
        assert st3["errors"] >= 1 and "rc=1" in st3["last_error"]
        svc2.close()
    finally:
        env.db.close()


class _HideSensorRepo:
    """屏蔽 SensorRepository 方法：模拟未实现可选能力的存储后端。"""

    def __init__(self, db: Any) -> None:
        self._db = db

    def __getattr__(self, name: str) -> Any:
        if name in SENSOR_REPO_METHODS:
            raise AttributeError(name)
        return getattr(self._db, name)


class _FailingReads:
    """list_sensor_states / list_rules / list_spaces 抛错：验证只告警并继续发事件实体。"""

    def __init__(self, db: Any) -> None:
        self._db = db

    def list_sensor_states(self, **_kw: Any) -> Any:
        raise RuntimeError("sensor db broken")

    def list_rules(self) -> Any:
        raise RuntimeError("rules broken")

    def list_spaces(self) -> Any:
        raise RuntimeError("spaces broken")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


def test_ha_discovery_degrades_without_sensor_repo_or_broken_reads(tmp_path: Path) -> None:
    env = _seed(tmp_path, sensors=(("window", "open"),))
    s = _settings(tmp_path, ha_discovery_enabled=True)
    try:
        # 无 SensorRepository：跳过传感器实体，仅事件实体；不报错
        fake = _FakeHaClient()
        svc = HaDiscoveryService(s, _HideSensorRepo(env.db), client=fake)
        svc.start()
        fake.fire_connect(0)
        st = svc.stats()["discovery"]
        assert st["entities"] == 1 and st["errors"] == 0
        assert event_discovery_topic("homeassistant", "camwatch") in fake.topics()
        assert fake.payload_for(sensor_discovery_topic(
            "homeassistant", "camwatch", env.space.id, "s1",
        )) is None
        svc.close()

        # 读取异常：记录 last_error，仍发布事件实体（event_types 回退预置 5 类）
        fake2 = _FakeHaClient()
        broken = HaDiscoveryService(s, _FailingReads(env.db), client=fake2)
        broken.start()
        fake2.fire_connect(0)
        st2 = broken.stats()["discovery"]
        assert st2["errors"] >= 1 and "sensor db broken" in st2["last_error"]
        ev_cfg = json.loads(fake2.payload_for(event_discovery_topic("homeassistant", "camwatch")))
        assert ev_cfg["event_types"] == [
            "fall", "stranger", "pet_appear", "window_open", "water_leak",
        ]
        assert st2["entities"] == 1
        broken.close()
    finally:
        env.db.close()


# --------------------------------------------------------------------------- 装配 / 健康 / 路由
def test_ha_build_state_health_multichannel_and_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    s = _settings(
        tmp_path, notifier_impls="mqtt,ha", ha_url="http://ha.local:8123",
        ha_token="very-secret-token", ha_notify_service="notify.mobile_app_phone",
    )
    state = build_state(s)
    set_state(state)
    try:
        assert state.ha is not None and state.ha.enabled is False
        assert state.effective_impls["notifier"] == "mqtt,ha"
        assert state.component_errors == {}
        body = _health_payload(state)
        ha = body["home_assistant"]
        assert ha["discovery"]["enabled"] is False and ha["discovery"]["running"] is False
        assert ha["discovery"]["prefix"] == "homeassistant"
        assert ha["discovery"]["node_id"] == "camwatch"
        assert ha["notify"]["enabled"] is True and ha["notify"]["url_configured"] is True
        assert ha["notify"]["token_configured"] is True
        assert ha["notify"]["service"] == "notify.mobile_app_phone"
        assert "very-secret-token" not in json.dumps(body, ensure_ascii=False)

        # /api/health 走真实应用；刷新路由：Discovery 未启用 → 400
        from fastapi.testclient import TestClient

        client = TestClient(create_app(s))
        health = client.get("/api/health").json()["home_assistant"]
        assert health["discovery"]["enabled"] is False
        assert health["notify"]["enabled"] is True
        resp = client.post("/api/ha/discovery/refresh")
        assert resp.status_code == 400 and "未启用" in resp.json()["detail"]

        # 未经 build_state 装配（ha 为空）时健康回退段
        ha_service = state.ha
        state.ha = None
        fallback = _health_payload(state)["home_assistant"]
        assert fallback["discovery"]["enabled"] is False and fallback["discovery"]["entities"] == 0
        assert fallback["notify"]["enabled"] is True
        state.ha = ha_service
    finally:
        set_state(None)
        state.shutdown()


def test_ha_refresh_route_guards_and_success() -> None:
    from fastapi import HTTPException

    class _FakeHa:
        def __init__(self, enabled: bool, result: dict[str, Any]) -> None:
            self.enabled = enabled
            self._result = result
            self.calls = 0

        def refresh(self) -> dict[str, Any]:
            self.calls += 1
            return dict(self._result)

    with pytest.raises(HTTPException) as exc:
        refresh_ha_discovery(SimpleNamespace(ha=None))  # type: ignore[arg-type]
    assert exc.value.status_code == 503

    disabled = _FakeHa(False, {"ok": False, "enabled": False, "error": "HA Discovery 未启用"})
    with pytest.raises(HTTPException) as exc2:
        refresh_ha_discovery(SimpleNamespace(ha=disabled))  # type: ignore[arg-type]
    assert exc2.value.status_code == 400

    offline = _FakeHa(True, {"ok": False, "enabled": True, "error": "未连接 MQTT"})
    with pytest.raises(HTTPException) as exc3:
        refresh_ha_discovery(SimpleNamespace(ha=offline))  # type: ignore[arg-type]
    assert exc3.value.status_code == 503 and "未连接" in exc3.value.detail

    ok_result = {"ok": True, "enabled": True, "entities": 2, "states": 1, "removed": 0}
    ok = _FakeHa(True, ok_result)
    assert refresh_ha_discovery(SimpleNamespace(ha=ok)) == ok_result  # type: ignore[arg-type]
    assert ok.calls == 1
