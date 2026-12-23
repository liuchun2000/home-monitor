"""M6 传感器输入与 VLM 融合验收。

覆盖：模型校验/active 映射、schema v6 迁移幂等与可选协议边界（SensorRepository 不并入
Storage）、仓储 CRUD/过滤/级联、MQTT 主题载荷解析与订阅器（假 client 降级/拒收）、
ZoneEvaluator 目标匹配与运行时镜像、fuse_verdict 各融合分支与门控依据、服务输入
（校验/持久化/迟到读数/事件总线/重置/关闭融合）、worker 恢复传感器上下文 + 传感器覆盖
命中/恢复/冲突证据 + 状态持久化、强制跳过无变化门控、区域切换清传感器上下文、REST
全链路与降级/健康、配置默认值与 env 校验。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.routes.system import _health_payload  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.events import EventBus  # noqa: E402
from camwatch.models import (  # noqa: E402
    SENSOR_EVENT,
    Camera,
    EventRule,
    SensorEvent,
    SensorReadingBase,
    SensorState,
    Space,
    TriggerMode,
    WatchZone,
    ZoneBinding,
)
from camwatch.pipeline._worker_common import RuleRuntime  # noqa: E402
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.sensor_mqtt import SensorMqttSubscriber, parse_sensor_message  # noqa: E402
from camwatch.sensors import (  # noqa: E402
    SENSOR_REPO_METHODS,
    SensorFusionService,
    ZoneEvaluator,
    apply_reading_to_runtime,
    apply_state_to_runtime,
    cleanup_space_sensors,
    clear_runtime_sensor,
    fuse_verdict,
    has_sensor_repository,
    restore_rule_sensors,
    sensor_health,
)
from camwatch.storage import Database, SCHEMA_VERSION, Storage  # noqa: E402
from camwatch.storage.factory import storage_methods  # noqa: E402
from camwatch.storage.protocols import SensorRepository  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import StubDetector  # noqa: E402
from camwatch.vision.vlm import StubVlm, VlmVerdict  # noqa: E402

_SQUARE = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "sensors.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False,
        stream_buffer_s=0.0, pet_monitor_enabled=False,
    )
    base.update(kw)
    return Settings(**base)


def _seed(tmp: Path, *, open_rule: bool = True) -> SimpleNamespace:
    db = Database(str(tmp / "sensors.db"))
    space = db.save_space(Space(name="客厅"))
    cam = db.save_camera(Camera(space_id=space.id, name="客厅-东"))
    rule = EventRule(
        id="window_open", name="窗户未关", trigger_mode=TriggerMode.SCHEDULE,
        idle_interval_s=0.05, window_s=0.0, vlm_max_frames=1,
        cooldown_s=0.0, confidence_threshold=0.5, save_evidence=False,
    )
    if open_rule:
        db.save_rule(rule)
    return SimpleNamespace(db=db, space=space, cam=cam, rule=rule, tmp=tmp)


def _wait_until(pred: Any, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _fake_worker(cam: Any, rule: EventRule) -> SimpleNamespace:
    rt = RuleRuntime(rule)
    return SimpleNamespace(camera=cam, runtimes={rule.id: rt})


def _fake_mqtt_client() -> Any:
    class FakeClient:
        def __init__(self) -> None:
            self.on_connect: Any = None
            self.on_disconnect: Any = None
            self.on_message: Any = None
            self.connected: list[tuple[str, int, int]] = []
            self.subscribed: list[tuple[str, int]] = []
            self.started: int = 0
            self.stopped: int = 0
            self.disconnected: int = 0

        def connect_async(self, host: str, port: int, keepalive: int) -> None:
            self.connected.append((host, port, keepalive))

        def loop_start(self) -> None:
            self.started += 1

        def loop_stop(self) -> None:
            self.stopped += 1

        def disconnect(self) -> None:
            self.disconnected += 1

        def subscribe(self, topic: str, qos: int = 0) -> None:
            self.subscribed.append((topic, qos))

    return FakeClient()


# --------------------------------------------------------------------------- 模型
def test_sensor_models_validation_and_active_mapping() -> None:
    wet = SensorReadingBase(space_id=" sp ", sensor_id=" leak-1 ", kind=" WATER_LEAK ", state=" WET ")
    assert wet.space_id == "sp" and wet.sensor_id == "leak-1"
    assert wet.kind == "water_leak" and wet.state == "wet" and wet.active is True
    assert wet.source == "http" and wet.zone_id == ""
    dry = SensorReadingBase(space_id="sp", sensor_id="leak-1", kind="water_leak", state="dry")
    assert dry.active is False
    opened = SensorReadingBase(space_id="sp", sensor_id="w1", kind="window", state="open", source=" MQTT ")
    assert opened.active is True and opened.source == "mqtt"
    closed = SensorReadingBase(space_id="sp", sensor_id="w1", kind="window", state="closed")
    assert closed.active is False
    # 计算字段 active 进入 JSON 视图（REST/证据消费方直接使用）
    dumped = opened.model_dump(mode="json")
    assert dumped["active"] is True and dumped["kind"] == "window"
    ev = SensorEvent(space_id="sp", sensor_id="w1", kind="window", state="open")
    assert ev.id and ev.active is True
    for bad in (
        dict(space_id=" ", sensor_id="s", kind="window", state="open"),
        dict(space_id="sp", sensor_id=" ", kind="window", state="open"),
        dict(space_id="sp", sensor_id="x" * 65, kind="window", state="open"),
        dict(space_id="sp", sensor_id="s", kind="door", state="open"),
        dict(space_id="sp", sensor_id="s", kind="window", state="wet"),
        dict(space_id="sp", sensor_id="s", kind="water_leak", state="open"),
        dict(space_id="sp", sensor_id="s", kind="window", state=" "),
    ):
        with pytest.raises(Exception):
            SensorReadingBase(**bad)
    st = SensorState(space_id="sp", sensor_id="w1", kind="window", state="open", last_ts="2026-01-01T00:00:00+00:00")
    assert st.active is True and st.updated_at
    assert SensorState(space_id="sp", sensor_id="w1", kind="window", state="closed").active is False
    with pytest.raises(Exception):
        SensorState(space_id="", sensor_id="w1", kind="window", state="open")
    with pytest.raises(Exception):
        SensorState(space_id="sp", sensor_id="w1", kind="window", state="wet")
    with pytest.raises(Exception):
        SensorState(space_id="sp", sensor_id="w1", kind="generic", state="open")


# --------------------------------------------------------------------------- 存储
def test_sensors_schema_v6_migration_and_optional_protocol_boundary() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-mig-"))
    path = str(tmp / "mig.db")
    db = Database(path)
    try:
        assert SCHEMA_VERSION == 6 and db.schema_version == 6
        assert isinstance(db, SensorRepository) and isinstance(db, Storage)
        for name in SENSOR_REPO_METHODS:
            assert name not in storage_methods(), f"SensorRepository 方法 {name} 不应并入 Storage 必选协议"
        space = db.save_space(Space(name="旧空间"))
        db.add_sensor_event(SensorEvent(space_id=space.id, sensor_id="s1", kind="window", state="open"))
        # 模拟 v5 老库：v6 表不存在且 user_version=5
        with db._lock, db._conn:
            for table in ("sensor_states", "sensor_events"):
                db._conn.execute(f"DROP TABLE {table}")
            db._conn.execute("PRAGMA user_version = 5")
        db.close()
        db = Database(path)
        assert db.schema_version == 6
        tables = {
            str(r["name"]) for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"sensor_events", "sensor_states"} <= tables
        assert [s.name for s in db.list_spaces()] == ["旧空间"]
        assert db.list_sensor_events() == []  # v6 表重建后旧传感器行不存在
        db._migrate()
        db._init_schema()
        assert db.schema_version == 6
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_sensor_repository_crud_filters_cascade() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-repo-"))
    db = Database(str(tmp / "repo.db"))
    try:
        sp1 = db.save_space(Space(name="客厅"))
        sp2 = db.save_space(Space(name="厨房"))
        z1 = db.save_zone(WatchZone(space_id=sp1.id, name="窗", kind="window", points=_SQUARE))
        e1 = db.add_sensor_event(SensorEvent(
            space_id=sp1.id, sensor_id="w1", kind="window", state="open",
            zone_id=z1.id, ts="2026-01-01T00:00:01+00:00",
        ))
        e2 = db.add_sensor_event(SensorEvent(
            space_id=sp1.id, sensor_id="w1", kind="window", state="closed",
            ts="2026-01-01T00:00:05+00:00",
        ))
        e3 = db.add_sensor_event(SensorEvent(
            space_id=sp2.id, sensor_id="leak", kind="water_leak", state="wet",
            ts="2026-01-01T00:00:03+00:00",
        ))
        assert {e.id for e in db.list_sensor_events()} == {e1.id, e2.id, e3.id}
        assert [e.id for e in db.list_sensor_events(space_id=sp1.id)] == [e2.id, e1.id]
        assert [e.id for e in db.list_sensor_events(zone_id=z1.id)] == [e1.id]
        assert [e.id for e in db.list_sensor_events(sensor_id="leak")] == [e3.id]
        assert [e.id for e in db.list_sensor_events(kind="window", limit=1)] == [e2.id]
        assert len(db.list_sensor_events(limit=0)) == 1  # 下限夹到 1
        assert len(db.list_sensor_events(limit=99999)) == 3

        st = SensorState(
            space_id=sp1.id, sensor_id="w1", zone_id=z1.id, kind="window",
            state="open", source="http", last_ts=e1.ts, updated_at="2026-01-01T00:00:01+00:00",
        )
        db.save_sensor_state(st)
        st2 = SensorState(
            space_id=sp2.id, sensor_id="leak", kind="water_leak", state="wet",
            source="mqtt", last_ts=e3.ts, updated_at="2026-01-01T00:00:03+00:00",
        )
        db.save_sensor_state(st2)
        got = db.get_sensor_state(sp1.id, "w1")
        assert got is not None and got.active is True and got.zone_id == z1.id
        assert db.get_sensor_state(sp1.id, "missing") is None
        assert [s.sensor_id for s in db.list_sensor_states(space_id=sp1.id)] == ["w1"]
        assert [s.sensor_id for s in db.list_sensor_states(zone_id=z1.id)] == ["w1"]
        assert [s.sensor_id for s in db.list_sensor_states(kind="water_leak")] == ["leak"]
        assert len(db.list_sensor_states()) == 2
        # upsert 更新状态
        db.save_sensor_state(SensorState(
            space_id=sp1.id, sensor_id="w1", zone_id=z1.id, kind="window",
            state="closed", source="mqtt", last_ts=e2.ts, updated_at="2026-01-01T00:00:05+00:00",
        ))
        assert db.get_sensor_state(sp1.id, "w1").state == "closed"  # type: ignore[union-attr]
        assert len(db.list_sensor_states()) == 2
        assert db.delete_sensor_state(sp1.id, "w1") is True
        assert db.delete_sensor_state(sp1.id, "w1") is False
        # 空间级联：只清该空间状态与事件
        db.save_sensor_state(st)
        removed = db.delete_sensors_for_space(sp1.id)
        assert removed == 1
        assert db.list_sensor_events(space_id=sp1.id) == []
        assert db.list_sensor_states(space_id=sp1.id) == []
        assert db.list_sensor_events(space_id=sp2.id) and db.list_sensor_states(space_id=sp2.id)
        assert db.delete_sensors_for_space("no-such") == 0
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- MQTT
def test_parse_sensor_message_and_subscriber() -> None:
    payload = json.dumps({"kind": "window", "state": "open"}).encode()
    parsed = parse_sensor_message("camwatch/sensor/sp1/win-1", payload)
    assert parsed["space_id"] == "sp1" and parsed["sensor_id"] == "win-1"
    assert parsed["source"] == "mqtt" and parsed["kind"] == "window"
    parsed2 = parse_sensor_message(
        "camwatch/sensor/win-2",
        b'{"space_id":"sp1","kind":"window","state":"closed","source":"edge"}',
    )
    assert parsed2["space_id"] == "sp1" and parsed2["sensor_id"] == "win-2"
    assert parsed2["source"] == "edge"
    parsed3 = parse_sensor_message(
        "camwatch/sensor",
        b'{"space_id":"sp1","sensor_id":"leak-1","kind":"water_leak","state":"wet"}',
    )
    assert parsed3["sensor_id"] == "leak-1" and parsed3["source"] == "mqtt"
    for topic, body in (
        ("camwatch/incident/x/y", payload),
        ("camwatch/sensor/a//b", payload),
        ("camwatch/sensor/a/b/c", payload),
        ("camwatch/sensor/a", b"not-json"),
        ("camwatch/sensor/a", json.dumps([1, 2]).encode()),
        ("camwatch/sensor/a", b"\xff\xfe"),
        ("camwatch/sensor/win-1", b'{"kind":"window","state":"open"}'),
        ("camwatch/sensor", b'{"space_id":"sp1","kind":"window","state":"open"}'),
        ("camwatch/sensor", b'{"sensor_id":"w1","kind":"window","state":"open"}'),
    ):
        with pytest.raises(ValueError):
            parse_sensor_message(topic, body)

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-mqtt-"))
    try:
        off_settings = _settings(tmp, sensor_mqtt_enabled=False)
        service = SimpleNamespace(ingest_payload=lambda data, source="http": data)
        client = _fake_mqtt_client()
        sub = SensorMqttSubscriber(off_settings, service, client=client)
        sub.start()
        assert sub.stats()["running"] is False and client.started == 0
        sub.close()

        settings = _settings(tmp, sensor_mqtt_enabled=True, sensor_mqtt_topic_prefix="home/sensor")
        seen: list[dict[str, Any]] = []

        def ingest_payload(data: dict[str, Any], *, source: str = "http") -> dict[str, Any]:
            if data.get("state") == "bad":
                raise ValueError("坏状态")
            seen.append({**data, "_source_arg": source})
            return {"ok": True}

        sub = SensorMqttSubscriber(settings, SimpleNamespace(ingest_payload=ingest_payload), client=client)
        assert sub.qos == 1 and sub.topic_prefix == "home/sensor"
        sub.start()
        assert sub.stats()["running"] is True and client.started == 1
        assert client.connected == [("127.0.0.1", 1883, 30)]
        client.on_connect(client, None, None, 0)
        assert client.subscribed == [("home/sensor/#", 1)]
        msg = SimpleNamespace(
            topic="home/sensor/sp1/win-1",
            payload=b'{"kind":"window","state":"open"}',
        )
        client.on_message(client, None, msg)
        assert seen and seen[0]["sensor_id"] == "win-1" and seen[0]["_source_arg"] == "mqtt"
        assert sub.stats()["accepted"] == 1
        # 业务校验失败与坏主题都计入 rejected，不抛到 paho 回调线程
        assert sub.handle_message("home/sensor/sp1/win-1", b'{"kind":"window","state":"bad"}') is False
        assert sub.handle_message("home/sensor/sp1/win-1", b"oops") is False
        assert sub.stats()["rejected"] == 2 and "MQTT 传感器消息被拒绝" in sub.stats()["last_error"]
        sub.close()
        assert client.stopped == 1 and client.disconnected == 1 and sub.stats()["running"] is False
        client.on_disconnect(client, None)

        # 客户端构造失败只记录错误，不抛
        fail = SensorMqttSubscriber(
            settings, SimpleNamespace(ingest_payload=ingest_payload),
            client_factory=lambda: (_ for _ in ()).throw(RuntimeError("broker 缺失")),
        )
        fail.start()
        assert fail.stats()["running"] is False and "broker 缺失" in fail.stats()["last_error"]

        # 服务 start 仅在可用且开启时转调订阅器
        calls: list[str] = []
        holder = _seed(tmp)
        try:
            fake_sub = SimpleNamespace(start=lambda: calls.append("start"), close=lambda: calls.append("close"))
            svc_off = SensorFusionService(off_settings, holder.db, mqtt_subscriber=fake_sub)
            svc_off.start()
            assert calls == []
            svc_on = SensorFusionService(settings, holder.db, mqtt_subscriber=fake_sub)
            svc_on.start()
            svc_on.close()
            assert calls == ["start", "close"]
        finally:
            holder.db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 融合逻辑
def test_zone_evaluator_targets_mirror_and_reset() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-eval-"))
    db = Database(str(tmp / "eval.db"))
    try:
        sp1 = db.save_space(Space(name="客厅"))
        sp2 = db.save_space(Space(name="卧室"))
        cam1 = db.save_camera(Camera(space_id=sp1.id, name="客厅-东"))
        cam2 = db.save_camera(Camera(space_id=sp2.id, name="卧室-北"))
        win_rule = db.save_rule(EventRule(
            id="window_open", name="窗户未关", trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=5.0, window_s=0.0,
        ))
        leak_rule = db.save_rule(EventRule(
            id="water_leak", name="漏水", trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=5.0, window_s=0.0,
        ))
        obj_rule = db.save_rule(EventRule(
            id="fall", name="摔倒", trigger_mode=TriggerMode.OBJECT, window_s=2.0,
        ))
        off_rule = db.save_rule(EventRule(
            id="window_off", name="停用窗", enabled=False, trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=5.0, window_s=0.0,
        ))
        z_win1 = db.save_zone(WatchZone(space_id=sp1.id, name="窗1", kind="window", points=_SQUARE))
        z_win2 = db.save_zone(WatchZone(space_id=sp1.id, name="窗2", kind="window", points=_SQUARE))
        z_leak = db.save_zone(WatchZone(space_id=sp1.id, name="地面", kind="water_leak", points=_SQUARE))
        z_region = db.save_zone(WatchZone(space_id=sp1.id, name="区域", kind="region", points=_SQUARE))
        z_win_bed = db.save_zone(WatchZone(space_id=sp2.id, name="卧室窗", kind="window", points=_SQUARE))
        b_win = db.save_zone_binding(ZoneBinding(zone_id=z_win1.id, camera_id=cam1.id, rule_id=win_rule.id))
        db.save_zone_binding(ZoneBinding(zone_id=z_leak.id, camera_id=cam1.id, rule_id=leak_rule.id))
        db.save_zone_binding(ZoneBinding(zone_id=z_win2.id, camera_id=cam1.id, rule_id=obj_rule.id))
        db.save_zone_binding(ZoneBinding(zone_id=z_win1.id, camera_id=cam1.id, rule_id=off_rule.id))
        db.save_zone_binding(ZoneBinding(zone_id=z_region.id, camera_id=cam1.id, rule_id="no_rule"))
        db.save_zone_binding(ZoneBinding(zone_id=z_win_bed.id, camera_id=cam2.id, rule_id="window_open"))
        # 停用绑定（另一规则）
        extra_rule = db.save_rule(EventRule(
            id="window_extra", name="窗2规则", trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=5.0, window_s=0.0,
        ))
        db.save_zone_binding(ZoneBinding(
            zone_id=z_win1.id, camera_id=cam1.id, rule_id=extra_rule.id, enabled=False,
        ))
        w1 = _fake_worker(cam1, win_rule)
        w1.runtimes[leak_rule.id] = RuleRuntime(leak_rule)
        w2 = _fake_worker(cam2, win_rule)
        workers = {cam1.id: w1, cam2.id: w2}
        settings = _settings(tmp)
        ev = ZoneEvaluator(settings, db, worker_lookup=lambda: workers)

        read_win = SensorReadingBase(space_id=sp1.id, sensor_id="win-1", kind="window", state="open")
        targets = ev.targets(read_win)
        assert [(t["camera_id"], t["rule_id"], t["zone_id"]) for t in targets] == [
            (cam1.id, win_rule.id, z_win1.id)
        ]
        read_leak = SensorReadingBase(space_id=sp1.id, sensor_id="leak-1", kind="water_leak", state="wet")
        assert [t["rule_id"] for t in ev.targets(read_leak)] == [leak_rule.id]
        read_zone = SensorReadingBase(
            space_id=sp1.id, sensor_id="win-1", kind="window", state="open", zone_id=z_win2.id,
        )
        assert ev.targets(read_zone) == []  # 指定区域未绑定该规则
        assert ev.targets(SensorReadingBase(
            space_id="no-space", sensor_id="w", kind="window", state="open",
        )) == []

        # 应用到运行时：active 首次触发强制复核
        rt = w1.runtimes[win_rule.id]
        res = ev.apply(read_win)
        assert res["matched"] == 1 and res["forced"] == 1
        applied = res["applied"][0]
        assert applied["rule_id"] == win_rule.id and applied["forced"] is True and applied["prev_active"] is None
        assert rt.sensor_active is True and rt.sensor_id == "win-1" and rt.sensor_kind == "window"
        assert rt.sensor_state == "open" and rt.sensor_zone_id == z_win1.id and rt.sensor_ts
        assert rt.sensor_force_check is True
        # 重复同一 active 不强制
        rt.sensor_force_check = False
        res2 = ev.apply(read_win)
        assert res2["forced"] == 0 and rt.sensor_force_check is False
        # active→inactive 且上次命中（last_verdict=True）才强制复核
        closed = SensorReadingBase(space_id=sp1.id, sensor_id="win-1", kind="window", state="closed")
        rt.last_verdict = None
        assert ev.apply(closed)["forced"] == 0
        rt.sensor_active = True
        rt.last_verdict = True
        assert ev.apply(closed)["forced"] == 1 and rt.sensor_active is False
        # 改绑区域：清 last_verdict 并强制复核、更新 sensor_zone_id
        rt.last_verdict = True
        rt.sensor_force_check = False
        b_win.zone_id = z_win2.id
        db.save_zone_binding(b_win)
        res3 = ev.apply(read_win)
        assert res3["forced"] == 1 and rt.sensor_zone_id == z_win2.id
        assert rt.last_verdict is None and rt.sensor_active is True
        # 关闭融合：不匹配也不镜像
        rt.sensor_force_check = False
        off = _settings(tmp, sensor_fusion_enabled=False)
        res4 = ZoneEvaluator(off, db, worker_lookup=lambda: workers).apply(read_leak)
        assert res4 == {"matched": 0, "applied": [], "forced": 0}
        assert w1.runtimes[leak_rule.id].sensor_active is None
        # 无 worker / worker 查询异常均安全跳过
        assert ZoneEvaluator(settings, db).apply(read_leak)["matched"] == 1
        noisy = ZoneEvaluator(
            settings, db, worker_lookup=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert noisy.apply(read_leak)["applied"] == []
        # 清理
        clear_runtime_sensor(rt)
        assert rt.sensor_active is None and rt.sensor_id == "" and rt.sensor_force_check is False
        # 启动恢复：取绑定区域同类型最新状态；非 schedule/无绑定跳过
        db.save_sensor_state(SensorState(
            space_id=sp1.id, sensor_id="old", kind="window", state="closed",
            last_ts="2026-01-01T00:00:01+00:00", updated_at="2026-01-01T00:00:01+00:00",
        ))
        db.save_sensor_state(SensorState(
            space_id=sp1.id, sensor_id="new", zone_id=z_win2.id, kind="window", state="open",
            last_ts="2026-01-01T00:00:02+00:00", updated_at="2026-01-01T09:00:00+00:00",
        ))
        db.save_sensor_state(SensorState(
            space_id=sp1.id, sensor_id="leak-1", kind="water_leak", state="wet",
            last_ts="2026-01-01T00:00:02+00:00", updated_at="2026-01-01T08:00:00+00:00",
        ))
        rt2 = RuleRuntime(win_rule)
        leak_rt = w1.runtimes[leak_rule.id]
        restore_rule_sensors(db, cam1.id, {win_rule.id: rt2, leak_rule.id: leak_rt})
        assert rt2.sensor_active is True and rt2.sensor_id == "new"
        assert rt2.sensor_zone_id == z_win2.id and rt2.sensor_force_check is False
        assert leak_rt.sensor_active is True and leak_rt.sensor_id == "leak-1"
        # 仅 active 状态恢复但非绑定区域（zone_id 不匹配）不回填
        other = RuleRuntime(leak_rule)
        db.delete_sensor_state(sp1.id, "leak-1")
        db.save_sensor_state(SensorState(
            space_id=sp1.id, sensor_id="leak-z", zone_id=z_win1.id, kind="water_leak",
            state="wet", updated_at="2026-01-01T00:00:00+00:00",
        ))
        restore_rule_sensors(db, cam1.id, {leak_rule.id: other})
        assert other.sensor_active is None
        # 无仓储能力包装跳过
        restore_rule_sensors(object(), cam1.id, {win_rule.id: RuleRuntime(win_rule)})
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_fuse_verdict_branches_and_apply_helpers() -> None:
    rule = EventRule(
        id="r", name="窗", trigger_mode=TriggerMode.SCHEDULE, idle_interval_s=5.0,
        window_s=0.0, confidence_threshold=0.6,
    )

    def make_rt(active: bool | None) -> SimpleNamespace:
        return SimpleNamespace(
            sensor_active=active, sensor_id="win-1", sensor_kind="window",
            sensor_state="open" if active else "closed", sensor_zone_id="z1",
            sensor_ts="2026-01-01T08:00:00+08:00", sensor_force_check=False,
            last_verdict=None,
        )

    miss = VlmVerdict(False, 0.2, "画面未见异常", {"k": 1})
    hit = VlmVerdict(True, 0.9, "窗开着", {"k": 2})
    # 无传感器上下文：原样返回且 note None
    fused, note = fuse_verdict(make_rt(None), miss, rule)
    assert fused is miss and note is None
    # active + 未命中 → 覆盖为命中，置信度抬到阈值，保留原判
    fused, note = fuse_verdict(make_rt(True), miss, rule)
    assert fused.is_event is True and abs(fused.confidence - 0.6) < 1e-9
    assert "传感器确认" in fused.reason and "画面未见异常" in fused.reason
    sf = fused.raw["sensor_fusion"]
    assert sf["override"] is True and sf["vlm_is_event"] is False
    assert sf["vlm_confidence"] == 0.2 and sf["sensor_id"] == "win-1"
    assert note is not None and note["fusion"] == "override" and note["active"] is True
    # active + 命中 → 一致，不改判定
    fused, note = fuse_verdict(make_rt(True), hit, rule)
    assert fused.is_event is True and abs(fused.confidence - 0.9) < 1e-9
    assert fused.raw["sensor_fusion"]["agreement"] is True
    assert note is not None and note["fusion"] == "agree"
    # inactive + 命中 → 冲突但保留事件
    fused, note = fuse_verdict(make_rt(False), hit, rule)
    assert fused.is_event is True and fused.raw["sensor_fusion"]["conflict"] is True
    assert note is not None and note["fusion"] == "conflict" and note["active"] is False
    # inactive + 未命中 → 一致未命中，原置信度保留
    fused, note = fuse_verdict(make_rt(False), miss, rule)
    assert fused.is_event is False and abs(fused.confidence - 0.2) < 1e-9
    assert fused.raw["sensor_fusion"]["consistent"] is True
    assert note is not None and note["fusion"] == "inactive"

    # 上下文镜像辅助
    rt = RuleRuntime(rule)
    read_open = SensorReadingBase(space_id="sp", sensor_id="win-1", kind="window", state="open")
    read_closed = SensorReadingBase(space_id="sp", sensor_id="win-1", kind="window", state="closed")
    assert apply_reading_to_runtime(rt, read_open) is True
    assert rt.sensor_active is True and rt.sensor_kind == "window" and rt.sensor_force_check is True
    rt.sensor_force_check = False
    assert apply_reading_to_runtime(rt, read_open) is False  # 重复 active 不强制
    rt.last_verdict = True
    assert apply_reading_to_runtime(rt, read_closed) is True  # 命中后恢复强制复核
    assert rt.sensor_active is False and rt.sensor_force_check is True
    rt.last_verdict = None
    rt.sensor_force_check = False
    assert apply_reading_to_runtime(rt, read_closed) is False
    rt2 = RuleRuntime(rule)
    apply_state_to_runtime(rt2, SensorState(
        space_id="sp", sensor_id="win-9", zone_id="", kind="window", state="open",
        last_ts="2026-01-01T00:00:00+00:00", updated_at="2026-01-01T00:00:00+00:00",
    ), zone_id="zone-9")
    assert rt2.sensor_active is True and rt2.sensor_zone_id == "zone-9"
    assert rt2.sensor_force_check is False


# --------------------------------------------------------------------------- 服务
def test_service_ingest_persist_stale_bus_fusion_and_reset() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-svc-"))
    env = _seed(tmp)
    db = env.db
    try:
        settings = _settings(tmp, sensor_fusion_enabled=True)
        zone = db.save_zone(WatchZone(space_id=env.space.id, name="窗", kind="window", points=_SQUARE))
        db.save_zone_binding(ZoneBinding(zone_id=zone.id, camera_id=env.cam.id, rule_id=env.rule.id))
        worker = _fake_worker(env.cam, env.rule)
        rt = worker.runtimes[env.rule.id]
        bus = EventBus()
        received: list[dict[str, Any]] = []
        bus.subscribe(SENSOR_EVENT, lambda p: received.append(dict(p)))
        svc = SensorFusionService(settings, db, bus, worker_lookup=lambda: {env.cam.id: worker})

        res = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window",
            "state": "open", "ts": "2026-01-01T08:00:00+08:00",
        })
        assert res["ok"] is True and res["stale"] is False and res["emitted"] is True
        assert res["event"]["source"] == "http" and res["event"]["active"] is True
        assert res["state"]["active"] is True and res["state"]["source"] == "http"
        assert res["fusion"]["matched"] == 1 and res["fusion"]["forced"] == 1
        assert res["fusion"]["applied"][0]["rule_id"] == env.rule.id
        assert rt.sensor_active is True and rt.sensor_force_check is True
        assert rt.sensor_zone_id == zone.id
        assert db.get_sensor_state(env.space.id, "win-1").state == "open"  # type: ignore[union-attr]
        assert len(db.list_sensor_events(space_id=env.space.id)) == 1
        assert received and received[0]["event"] == SENSOR_EVENT
        assert received[0]["active"] is True and received[0]["fusion"][0]["rule_id"] == env.rule.id
        st = svc.stats()
        assert st["available"] is True and st["ingested"] == 1 and st["stale"] == 0
        assert st["emitted"] == 1 and st["fusion_forced"] == 1 and st["events"] == 1
        assert st["states"] == 1 and st["mqtt"]["enabled"] is False
        # 重复同一 active 不强制、但状态仍更新（last_ts 相同）
        rt.sensor_force_check = False
        res2 = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window",
            "state": "open", "ts": "2026-01-01T08:00:00+08:00",
        })
        assert res2["fusion"]["forced"] == 0 and svc.stats()["fusion_forced"] == 1
        # 迟到的旧读数：保留历史事件但不回退状态、不融合、不派发事件
        res_stale = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window",
            "state": "closed", "ts": "2026-01-01T07:59:00+08:00",
        })
        assert res_stale["ok"] is True and res_stale["stale"] is True and res_stale["emitted"] is False
        assert res_stale["state"]["state"] == "open"
        assert len(db.list_sensor_events(space_id=env.space.id)) == 3
        assert len(received) == 2  # 迟到事件不派发
        assert svc.stats()["stale"] == 1
        # 来源参数：载荷自带 source 时保留，MQTT 调用默认填 mqtt
        res_m = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-2", "kind": "window", "state": "closed",
            "ts": "2026-01-01T08:01:00+08:00",
        }, source="mqtt")
        assert res_m["event"]["source"] == "mqtt"
        res_own = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-3", "kind": "window", "state": "closed",
            "source": "edge", "ts": "2026-01-01T08:01:00+08:00",
        }, source="mqtt")
        assert res_own["event"]["source"] == "edge"
        # 校验：空间/区域存在/同空间/类型匹配
        with pytest.raises(ValueError):
            svc.ingest_payload({"space_id": "no-space", "sensor_id": "s", "kind": "window", "state": "open"})
        with pytest.raises(ValueError):
            svc.ingest_payload({
                "space_id": env.space.id, "sensor_id": "s", "kind": "window",
                "state": "open", "zone_id": "no-zone",
            })
        water_zone = db.save_zone(WatchZone(
            space_id=env.space.id, name="地面", kind="water_leak", points=_SQUARE,
        ))
        with pytest.raises(ValueError):
            svc.ingest_payload({
                "space_id": env.space.id, "sensor_id": "s", "kind": "window",
                "state": "open", "zone_id": water_zone.id,
            })
        other = db.save_space(Space(name="卧室"))
        other_zone = db.save_zone(WatchZone(
            space_id=other.id, name="卧室窗", kind="window", points=_SQUARE,
        ))
        with pytest.raises(ValueError):
            svc.ingest_payload({
                "space_id": env.space.id, "sensor_id": "s", "kind": "window",
                "state": "open", "zone_id": other_zone.id,
            })
        with pytest.raises(ValueError):
            svc.ingest_payload(["not", "a", "mapping"])
        with pytest.raises(ValueError):
            svc.ingest_payload({"space_id": env.space.id, "sensor_id": "s", "kind": "window", "state": "wet"})
        # 合法 zone_id 透传并通过校验
        res_z = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window",
            "state": "open", "zone_id": zone.id, "ts": "2026-01-01T08:02:00+08:00",
        })
        assert res_z["state"]["zone_id"] == zone.id and res_z["fusion"]["forced"] == 1
        rt.last_verdict = True
        # 清除状态：删最新状态、保留历史、清运行时上下文（同空间且 sensor_id 匹配）
        reset = svc.reset_state(env.space.id, "win-1")
        assert reset["ok"] is True and reset["deleted"] is True and reset["runtime_reset"] == 1
        assert db.get_sensor_state(env.space.id, "win-1") is None
        assert rt.sensor_active is None and rt.sensor_id == "" and rt.sensor_force_check is False
        assert len(db.list_sensor_events(space_id=env.space.id)) >= 4
        assert svc.reset_state(env.space.id, "win-1")["deleted"] is False
        # 查询过滤透传
        assert [e.sensor_id for e in svc.list_events(sensor_id="win-2")] == ["win-2"]
        assert {x.sensor_id for x in svc.list_states(space_id=env.space.id)} == {
            x.sensor_id for x in db.list_sensor_states(space_id=env.space.id)
        }

        # 关闭融合：只存不镜像/不强制
        off = _settings(tmp, sensor_fusion_enabled=False)
        worker2 = _fake_worker(env.cam, env.rule)
        svc_off = SensorFusionService(off, db, bus, worker_lookup=lambda: {env.cam.id: worker2})
        res_off = svc_off.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-off", "kind": "window", "state": "open",
        })
        assert res_off["ok"] is True and res_off["fusion"] == {"matched": 0, "applied": [], "forced": 0}
        assert worker2.runtimes[env.rule.id].sensor_active is None
        assert svc_off.stats()["fusion_enabled"] is False

        # 无 SensorRepository：不可用、读写安全降级
        class _NoSensorStorage:
            def __init__(self, wrapped: Any) -> None:
                self._inner = wrapped

            def __getattr__(self, name: str) -> Any:
                if name in SENSOR_REPO_METHODS:
                    raise AttributeError(name)
                return getattr(self._inner, name)

        wrapped = _NoSensorStorage(db)
        assert has_sensor_repository(wrapped) is False
        assert sensor_health(wrapped)["available"] is False
        assert "SensorRepository" in sensor_health(wrapped)["error"]
        assert cleanup_space_sensors(wrapped, env.space.id) == 0
        svc_bad = SensorFusionService(settings, wrapped)
        assert svc_bad.available is False and svc_bad.list_events() == [] and svc_bad.list_states() == []
        assert svc_bad.reset_state(env.space.id, "s") == {"ok": False, "deleted": False, "runtime_reset": 0}
        with pytest.raises(RuntimeError):
            svc_bad.ingest_payload({"space_id": env.space.id, "sensor_id": "s"})
        with pytest.raises(RuntimeError):
            svc_bad.ingest(SensorReadingBase(
                space_id=env.space.id, sensor_id="s", kind="window", state="open",
            ))
        assert svc_bad.stats()["available"] is False
        # 空间删除级联清理（helper 正常路径）
        assert cleanup_space_sensors(db, env.space.id) >= 1
        assert db.list_sensor_states(space_id=env.space.id) == []
        assert db.list_sensor_events(space_id=env.space.id) == []
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- worker
def test_schedule_worker_sensor_restore_override_persist_and_recover() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-worker-"))
    env = _seed(tmp)
    db = env.db
    try:
        settings = _settings(
            tmp, zone_roi_enabled=True, rule_state_persist=True,
            sensor_fusion_enabled=True,
        )
        zone = db.save_zone(WatchZone(space_id=env.space.id, name="窗", kind="window", points=_SQUARE))
        db.save_zone_binding(ZoneBinding(zone_id=zone.id, camera_id=env.cam.id, rule_id=env.rule.id))
        # 先落一条 active 传感器状态（尚无 worker）：worker 启动应恢复上下文
        seed_svc = SensorFusionService(settings, db)
        seed_svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window", "state": "open",
            "zone_id": zone.id, "ts": "2026-01-01T08:00:00+08:00",
        })
        assert seed_svc.list_states()[0].active is True

        vlm1 = StubVlm([{"is_event": False, "confidence": 0.3, "reason": "画面未见异常"}])
        w1 = CameraWorker(
            env.cam, [env.rule], settings, db, StubDetector([]), vlm1,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        rt = w1.runtimes[env.rule.id]
        assert rt.sensor_active is True and rt.sensor_id == "win-1"
        assert rt.sensor_zone_id == zone.id and rt.sensor_force_check is False
        assert rt.last_verdict is None
        w1.start()
        try:
            assert _wait_until(
                lambda: any(i.incident_type == env.rule.id for i in db.list_incidents())
            ), "传感器 active 应把 VLM 未命中融合升级为事件"
            inc = [i for i in db.list_incidents() if i.incident_type == env.rule.id][0]
            sensor_note = inc.evidence["gates"]["sensor"]
            assert sensor_note["fusion"] == "override" and sensor_note["active"] is True
            assert sensor_note["sensor_id"] == "win-1" and sensor_note["state"] == "open"
            fusion = inc.evidence["verdict"]["sensor_fusion"]
            assert fusion["override"] is True and fusion["vlm_is_event"] is False
            assert inc.evidence["confidence"] >= env.rule.confidence_threshold
            assert db.get_zone_state(env.cam.id, env.rule.id).last_verdict is True
        finally:
            w1.stop()

        # 传感器恢复（closed）→ 强制复核 → VLM 未命中确认恢复并派发 *_recovered
        svc = SensorFusionService(
            settings, db, worker_lookup=lambda: {env.cam.id: w1},
        )
        # w1 已停止但 runtimes 仍保留：直接验证强制标记
        res_closed = svc.ingest_payload({
            "space_id": env.space.id, "sensor_id": "win-1", "kind": "window", "state": "closed",
            "zone_id": zone.id, "ts": "2026-01-01T08:01:00+08:00",
        })
        assert res_closed["fusion"]["forced"] == 1
        assert w1.runtimes[env.rule.id].sensor_active is False
        assert w1.runtimes[env.rule.id].sensor_force_check is True

        # 新 worker：恢复 closed 上下文 + last_verdict=True → VLM 未命中翻转发 recovered
        vlm2 = StubVlm([{"is_event": False, "confidence": 0.3, "reason": "窗已关闭"}])
        w2 = CameraWorker(
            env.cam, [env.rule], settings, db, StubDetector([]), vlm2,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        rt2 = w2.runtimes[env.rule.id]
        assert rt2.sensor_active is False and rt2.last_verdict is True
        w2.start()
        try:
            assert _wait_until(
                lambda: any(
                    i.incident_type == f"{env.rule.id}_recovered" for i in db.list_incidents()
                )
            ), "传感器恢复上下文下 VLM 未命中应派发恢复事件"
            rec = [
                i for i in db.list_incidents() if i.incident_type == f"{env.rule.id}_recovered"
            ][0]
            note = rec.evidence["gates"]["sensor"]
            assert note["fusion"] == "inactive" and note["active"] is False
            assert rec.evidence["verdict"]["sensor_fusion"]["consistent"] is True
            assert db.get_zone_state(env.cam.id, env.rule.id).last_verdict is False
        finally:
            w2.stop()

        # VLM 命中但传感器未触发（closed）→ 保留事件并在证据标注 conflict
        before = len([i for i in db.list_incidents() if i.incident_type == env.rule.id])
        vlm3 = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "窗扇仍开着"}])
        w3 = CameraWorker(
            env.cam, [env.rule], settings, db, StubDetector([]), vlm3,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        assert w3.runtimes[env.rule.id].sensor_active is False
        w3.start()
        try:
            assert _wait_until(
                lambda: len([i for i in db.list_incidents() if i.incident_type == env.rule.id]) > before
            ), "VLM 命中应照常产生事件并标注传感器冲突"
            hit = [i for i in db.list_incidents() if i.incident_type == env.rule.id][0]
            note = hit.evidence["gates"]["sensor"]
            assert note["fusion"] == "conflict" and note["active"] is False
            assert hit.evidence["verdict"]["sensor_fusion"]["conflict"] is True
        finally:
            w3.stop()
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_schedule_force_bypass_unchanged_gate_and_zone_switch_clears_sensor() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-gate-"))
    env = _seed(tmp, open_rule=False)
    db = env.db
    try:
        import numpy as np

        rule = EventRule(
            id="window_long", name="长周期窗", trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=120.0, window_s=0.0, vlm_max_frames=1,
            cooldown_s=0.0, save_evidence=False,
        )
        db.save_rule(rule)
        z1 = db.save_zone(WatchZone(space_id=env.space.id, name="窗1", kind="window", points=_SQUARE))
        z2 = db.save_zone(WatchZone(space_id=env.space.id, name="窗2", kind="window", points=_SQUARE))
        binding = db.save_zone_binding(ZoneBinding(zone_id=z1.id, camera_id=env.cam.id, rule_id=rule.id))
        settings = _settings(
            tmp, schedule_gate_min_interval_s=1.0, schedule_max_interval_s=10000.0,
            schedule_change_threshold=0.01, zone_roi_enabled=True,
        )
        worker = CameraWorker(
            env.cam, [rule], settings, db, StubDetector([]), StubVlm([]),
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        rt = worker.runtimes[rule.id]
        submitted: list[str] = []
        worker._submit_vlm = lambda rt_: submitted.append(rt_.rule.id)  # type: ignore[method-assign]
        frame = np.full((180, 320, 3), 120, dtype=np.uint8)
        worker._step_rule(rt, 200.0, frame, [], 200.0)
        assert submitted == [rule.id] and rt.last_eval_ts == 200.0
        # 静止画面：无变化门控跳过
        worker._step_rule(rt, 320.0, frame, [], 320.0)
        assert submitted == [rule.id]
        assert "画面无变化" in worker._status.message
        # 传感器触发强制标记：跳过门控立即送检，且标记消费一次
        rt.sensor_force_check = True
        worker._step_rule(rt, 440.0, frame, [], 440.0)
        assert submitted == [rule.id, rule.id] and rt.sensor_force_check is False
        worker._step_rule(rt, 560.0, frame, [], 560.0)
        assert submitted == [rule.id, rule.id]  # 下一轮恢复门控

        # 区域切换：清 last_verdict 与传感器上下文
        apply_state_to_runtime(rt, SensorState(
            space_id=env.space.id, sensor_id="win-1", kind="window", state="open",
        ), zone_id=z1.id)
        rt.last_verdict = True
        rt.gate_notes["sensor"] = {"fusion": "agree"}
        assert worker._apply_zone(rt, frame) is not None
        assert rt.sensor_active is True and rt.zone_id_applied == z1.id
        binding.zone_id = z2.id
        db.save_zone_binding(binding)
        worker._apply_zone(rt, frame)
        assert rt.zone_id_applied == z2.id and rt.last_verdict is None
        assert rt.sensor_active is None and rt.sensor_id == "" and "sensor" not in rt.gate_notes
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- REST / 健康 / 降级 / 配置
def test_sensor_api_crud_health_guards_and_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-api-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(s))
    try:
        sp = client.post("/api/spaces", json={"name": "客厅"}).json()
        sp2 = client.post("/api/spaces", json={"name": "厨房"}).json()
        cam = client.post("/api/cameras", json={
            "name": "客厅-东", "space_id": sp["id"], "source_type": "direct",
            "pull_url": "rtsp://127.0.0.1/live",
        }).json()
        rules = state.db.list_rules()
        window_rule = next(r for r in rules if r.id == "window_open")
        zone = client.post("/api/zones", json={
            "space_id": sp["id"], "name": "窗", "kind": "window", "points": _SQUARE,
        }).json()
        water_zone = client.post("/api/zones", json={
            "space_id": sp["id"], "name": "地面", "kind": "water_leak", "points": _SQUARE,
        }).json()
        bound = client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": window_rule.id,
        })
        assert bound.status_code == 200

        r = client.post("/api/sensors/events", json={
            "space_id": sp["id"], "sensor_id": "win-1", "kind": "window",
            "state": "open", "zone_id": zone["id"],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["stale"] is False
        assert body["event"]["active"] is True and body["state"]["state"] == "open"
        assert body["fusion"]["matched"] == 1
        # 未被API校验拒绝的非法语义：未知空间/区域类型不匹配 400；模型非法 422
        assert client.post("/api/sensors/events", json={
            "space_id": "no-space", "sensor_id": "s", "kind": "window", "state": "open",
        }).status_code == 400
        assert client.post("/api/sensors/events", json={
            "space_id": sp["id"], "sensor_id": "s", "kind": "window",
            "state": "open", "zone_id": water_zone["id"],
        }).status_code == 400
        assert client.post("/api/sensors/events", json={
            "space_id": sp["id"], "sensor_id": "s", "kind": "window", "state": "wet",
        }).status_code == 422
        assert client.post("/api/sensors/events", json={
            "space_id": sp["id"], "sensor_id": "leak", "kind": "water_leak", "state": "wet",
        }).json()["state"]["active"] is True

        events = client.get(f"/api/sensors/events?space_id={sp['id']}&kind=window").json()
        assert len(events) == 1 and events[0]["sensor_id"] == "win-1"
        assert client.get("/api/sensors/events?sensor_id=leak").status_code == 200
        states = client.get(f"/api/sensors/states?space_id={sp['id']}").json()
        assert {x["sensor_id"] for x in states} == {"win-1", "leak"}
        dels = client.delete(f"/api/sensors/states/{sp['id']}/win-1")
        assert dels.status_code == 200
        assert dels.json() == {"ok": True, "deleted": True, "runtime_reset": 0}
        assert [x["sensor_id"] for x in client.get("/api/sensors/states").json()] == ["leak"]

        # 健康段落（build_state 已装配 sensors 服务）
        health = _health_payload(state)["sensors"]
        assert health["available"] is True and health["fusion_enabled"] is True
        assert health["events"] == 2 and health["states"] == 1
        assert health["ingested"] == 2 and health["mqtt"]["enabled"] is False
        api_health = client.get("/api/health").json()["sensors"]
        assert api_health["available"] is True and "mqtt" in api_health
        assert "view-sensors" in client.get("/").text
        # 未经 build_state 装配（服务为空）时路由懒构造并可用
        state.sensors = None
        lazy = client.get("/api/sensors/states")
        assert lazy.status_code == 200
        assert {x["sensor_id"] for x in lazy.json()} == {"leak"}
        assert state.sensors is not None and state.sensors.available is True

        # 空间删除级联清传感器状态/历史
        assert client.post("/api/sensors/events", json={
            "space_id": sp2["id"], "sensor_id": "leak-2", "kind": "water_leak", "state": "wet",
        }).status_code == 200
        assert state.db.get_sensor_state(sp2["id"], "leak-2") is not None
        assert client.delete(f"/api/spaces/{sp2['id']}").status_code == 200
        assert state.db.get_sensor_state(sp2["id"], "leak-2") is None
        assert state.db.list_sensor_events(space_id=sp2["id"]) == []
    finally:
        client.close()
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)

    # 降级：存储未实现 SensorRepository → 接口 503、健康 available=false、其余功能正常
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp2 = Path(tempfile.mkdtemp(prefix="camwatch-sensors-degrade-"))
    inner = Database(str(tmp2 / "nosensor.db"))

    class _NoSensorStorage:
        def __init__(self, wrapped: Any) -> None:
            self._inner = wrapped

        def __getattr__(self, name: str) -> Any:
            if name in SENSOR_REPO_METHODS:
                raise AttributeError(name)
            return getattr(self._inner, name)

    wrapped = _NoSensorStorage(inner)
    s2 = _settings(tmp2, db_path=str(tmp2 / "nosensor.db"))
    state2 = build_state(s2, db=wrapped)
    set_state(state2)
    try:
        assert state2.sensors is not None and state2.sensors.available is False
        health = _health_payload(state2)["sensors"]
        assert health["available"] is False and "SensorRepository" in health["error"]
        assert health["fusion_enabled"] is True
        client2 = TestClient(create_app(s2, db=wrapped))
        try:
            r = client2.get("/api/sensors/events")
            assert r.status_code == 503 and "SensorRepository" in r.json()["detail"]
            assert client2.post("/api/sensors/events", json={
                "space_id": "x", "sensor_id": "s", "kind": "window", "state": "open",
            }).status_code == 503
            assert client2.get("/api/sensors/states").status_code == 503
            assert client2.delete("/api/sensors/states/sp/s").status_code == 503
            sp = client2.post("/api/spaces", json={"name": "空空间"}).json()
            assert client2.delete(f"/api/spaces/{sp['id']}").status_code == 200
        finally:
            client2.close()
    finally:
        state2.shutdown()
        set_state(None)
        shutil.rmtree(tmp2, ignore_errors=True)


def test_sensors_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-sensors-cfg-"))
    try:
        for key in (
            "CAMWATCH_SENSOR_FUSION_ENABLED", "CAMWATCH_SENSOR_MQTT_ENABLED",
            "CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX", "CAMWATCH_SENSOR_MQTT_CLIENT_ID",
            "CAMWATCH_SENSOR_MQTT_QOS",
        ):
            monkeypatch.delenv(key, raising=False)
        s = _settings(tmp)
        assert s.sensor_fusion_enabled is True
        assert s.sensor_mqtt_enabled is False
        assert s.sensor_mqtt_topic_prefix == "camwatch/sensor"
        assert s.sensor_mqtt_client_id == "camwatch-sensor"
        assert s.sensor_mqtt_qos == 1
        monkeypatch.setenv("CAMWATCH_SENSOR_FUSION_ENABLED", "0")
        monkeypatch.setenv("CAMWATCH_SENSOR_MQTT_ENABLED", "1")
        monkeypatch.setenv("CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX", "/home/sensors/")
        monkeypatch.setenv("CAMWATCH_SENSOR_MQTT_CLIENT_ID", "gw-1")
        monkeypatch.setenv("CAMWATCH_SENSOR_MQTT_QOS", "2")
        s2 = _settings(tmp)
        assert s2.sensor_fusion_enabled is False and s2.sensor_mqtt_enabled is True
        assert s2.sensor_mqtt_topic_prefix == "home/sensors"
        assert s2.sensor_mqtt_client_id == "gw-1" and s2.sensor_mqtt_qos == 2
        monkeypatch.setenv("CAMWATCH_SENSOR_MQTT_QOS", "3")
        with pytest.raises(Exception):
            _settings(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
