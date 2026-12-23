"""M5 空间级区域 ROI 与规则状态持久化验收。

覆盖：模型校验与多边形外接矩形、SQLite schema v5 迁移（幂等 + 数据保留）、可选仓储
协议 ZoneRepository（不并入 Storage 必选）、区域/绑定/状态仓储 CRUD 与级联、区域
裁剪（外扩/兜底）、worker schedule 区域裁剪 + 证据 gates.zone + 状态持久化/重启恢复/
状态翻转、REST API 全链路与校验、空间/摄像头/规则删除守卫与清理、无仓储降级与配置。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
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
from camwatch.models import (  # noqa: E402
    Camera,
    EventRule,
    Space,
    TriggerMode,
    WatchZone,
    WatchZoneBase,
    ZoneBinding,
    ZoneBindingBase,
    ZoneState,
    zone_bbox,
)
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.storage import Database, SCHEMA_VERSION, Storage  # noqa: E402
from camwatch.storage.factory import storage_methods  # noqa: E402
from camwatch.storage.protocols import ZoneRepository  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import StubDetector  # noqa: E402
from camwatch.vision.vlm import StubVlm  # noqa: E402
from camwatch.zones import (  # noqa: E402
    ZONE_REPO_METHODS,
    cleanup_camera_zones,
    cleanup_rule_zones,
    crop_frame_to_zone,
    has_zone_repository,
    load_camera_zones,
    persist_rule_verdict,
    restore_rule_verdicts,
    zone_for_rule,
    zone_health,
)

_SQUARE = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75]]


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "zones.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
        pet_monitor_enabled=False,
    )
    base.update(kw)
    return Settings(**base)


def _seed(tmp: Path) -> SimpleNamespace:
    db = Database(str(tmp / "zones.db"))
    space = db.save_space(Space(name="客厅"))
    cam = db.save_camera(Camera(space_id=space.id, name="客厅-东"))
    rules = {r.id: r for r in db.list_rules()}
    window_rule = rules.get("window_open") or EventRule(
        id="window_open", name="窗户未关", trigger_mode=TriggerMode.SCHEDULE,
        idle_interval_s=120.0, window_s=0.0, vlm_max_frames=1,
    )
    if "window_open" not in rules:
        db.save_rule(window_rule)
    return SimpleNamespace(db=db, space=space, cam=cam, rule=window_rule, tmp=tmp)


# --------------------------------------------------------------------------- 模型
def test_zone_models_validation_bbox_and_defaults() -> None:
    assert zone_bbox(_SQUARE) == (0.25, 0.25, 0.75, 0.75)
    z = WatchZone(space_id=" sp ", name=" 窗户 ", kind=" WINDOW ", points=_SQUARE)
    assert z.space_id == "sp" and z.name == "窗户" and z.kind == "window"
    assert z.enabled is True and z.description == ""
    with pytest.raises(Exception):
        WatchZone(space_id=" ", name="窗", points=_SQUARE)
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name=" ", points=_SQUARE)
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", points=_SQUARE[:2])
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", points=[[0, 0], [1.5, 0], [1, 1]])
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", points=[[0, 0], [1, 1], [2, 2]])
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", points=[[0, 0], [0, 0], [0, 0]])
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", points=[[0, 0], ["a", 1], [1, 1]])
    with pytest.raises(Exception):
        WatchZone(space_id="sp", name="窗", kind="door", points=_SQUARE)
    with pytest.raises(Exception):
        ZoneBinding(zone_id="", camera_id="c", rule_id="r")
    with pytest.raises(Exception):
        ZoneBinding(zone_id="z", camera_id="c", rule_id=" ")
    b = ZoneBinding(zone_id="z", camera_id="c", rule_id="r")
    assert b.enabled is True
    with pytest.raises(Exception):
        ZoneState(camera_id="", rule_id="r")
    st = ZoneState(camera_id="c", rule_id="r")
    assert st.last_verdict is None and st.zone_id == ""
    # WatchZoneBase 单独校验（非法参数经模型构造直接抛出）
    with pytest.raises(Exception):
        WatchZoneBase(space_id="sp", name="x", points=[[0.1, 0.1], [0.2, 0.2]])


# --------------------------------------------------------------------------- 存储
def test_zones_schema_v5_migration_and_optional_protocol_boundary() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-mig-"))
    path = str(tmp / "mig.db")
    db = Database(path)
    try:
        assert SCHEMA_VERSION == 6 and db.schema_version == 6
        assert isinstance(db, ZoneRepository) and isinstance(db, Storage)
        assert "list_zones" not in storage_methods()
        space = db.save_space(Space(name="旧空间"))
        zone = db.save_zone(WatchZone(space_id=space.id, name="窗", points=_SQUARE))
        # 模拟 v4 老库：v5 表不存在且 user_version=4（当前版本 v6）
        with db._lock, db._conn:
            for table in ("zone_states", "zone_bindings", "watch_zones"):
                db._conn.execute(f"DROP TABLE {table}")
            db._conn.execute("PRAGMA user_version = 4")
        db.close()
        db = Database(path)
        assert db.schema_version == 6
        tables = {
            str(r["name"]) for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"watch_zones", "zone_bindings", "zone_states"} <= tables
        assert [s.name for s in db.list_spaces()] == ["旧空间"]
        assert db.get_zone(zone.id) is None  # v5 表被删后重建，旧区域行不存在
        # 幂等
        db._migrate()
        db._init_schema()
        assert db.schema_version == 6
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_zone_repository_crud_cascade_and_binding_uniqueness() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-repo-"))
    db = Database(str(tmp / "repo.db"))
    try:
        space = db.save_space(Space(name="客厅"))
        space2 = db.save_space(Space(name="卧室"))
        cam = db.save_camera(Camera(space_id=space.id, name="cam1"))
        cam2 = db.save_camera(Camera(space_id=space2.id, name="cam2"))
        z1 = db.save_zone(WatchZone(space_id=space.id, name="窗1", kind="window", points=_SQUARE))
        z2 = db.save_zone(WatchZone(space_id=space2.id, name="地2", kind="water_leak", points=_SQUARE))
        assert {z.id for z in db.list_zones()} == {z1.id, z2.id}
        assert [z.id for z in db.list_zones(space.id)] == [z1.id]
        assert db.get_zone(z1.id) == z1
        assert db.get_zone("ghost") is None
        z1b = db.save_zone(WatchZone(**{**z1.model_dump(), "name": "窗1改"}))
        assert z1b.name == "窗1改" and db.get_zone(z1.id).name == "窗1改"

        b1 = db.save_zone_binding(ZoneBinding(zone_id=z1.id, camera_id=cam.id, rule_id="window_open"))
        b2 = db.save_zone_binding(ZoneBinding(zone_id=z2.id, camera_id=cam2.id, rule_id="water_leak"))
        assert {b.id for b in db.list_zone_bindings()} == {b1.id, b2.id}
        assert [b.id for b in db.list_zone_bindings(zone_id=z1.id)] == [b1.id]
        assert [b.id for b in db.list_zone_bindings(camera_id=cam.id)] == [b1.id]
        assert [b.id for b in db.list_zone_bindings(rule_id="water_leak")] == [b2.id]
        assert db.get_zone_binding(b1.id) == b1 and db.get_zone_binding("ghost") is None
        b1u = db.save_zone_binding(ZoneBinding(**{**b1.model_dump(), "enabled": False}))
        assert b1u.enabled is False and db.get_zone_binding(b1.id).enabled is False
        with pytest.raises(sqlite3.IntegrityError):
            db.save_zone_binding(
                ZoneBinding(zone_id=z2.id, camera_id=cam.id, rule_id="window_open")
            )

        st = db.save_zone_state(ZoneState(
            camera_id=cam.id, rule_id="window_open", zone_id=z1.id, last_verdict=True,
        ))
        assert db.get_zone_state(cam.id, "window_open") == st
        assert db.get_zone_state("ghost", "r") is None
        db.save_zone_state(ZoneState(
            camera_id=cam.id, rule_id="window_open", zone_id=z1.id, last_verdict=False,
        ))
        assert db.get_zone_state(cam.id, "window_open").last_verdict is False
        db.save_zone_state(ZoneState(camera_id=cam.id, rule_id="water_leak"))
        assert db.get_zone_state(cam.id, "water_leak").last_verdict is None
        db.save_zone_state(ZoneState(camera_id=cam2.id, rule_id="water_leak", zone_id=z2.id))
        assert len(db.list_zone_states(camera_id=cam.id)) == 2
        assert len(db.list_zone_states()) == 3

        assert db.delete_zone_state(cam.id, "water_leak") is True
        assert db.delete_zone_state(cam.id, "water_leak") is False
        assert db.delete_zone_states_for_camera(cam2.id) == 1
        # 删除区域级联：绑定 + 引用它的状态
        assert db.delete_zone(z1.id) is True
        assert db.delete_zone(z1.id) is False
        assert db.list_zone_bindings(zone_id=z1.id) == []
        assert db.get_zone_state(cam.id, "window_open") is None
        assert db.delete_zone_binding(b2.id) is True and db.delete_zone_binding(b2.id) is False
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 裁剪/工具
def test_crop_frame_to_zone_and_fallbacks() -> None:
    import numpy as np

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    frame[45:55, 90:110] = 255
    zone = WatchZone(space_id="sp", name="窗", points=_SQUARE)
    cropped, note = crop_frame_to_zone(frame, zone, pad=0.0)
    assert cropped.shape == (50, 100, 3)
    assert note["zone_id"] == zone.id and note["bbox_norm"] == [0.25, 0.25, 0.75, 0.75]
    assert note["crop_px"] == [50, 25, 150, 75] and note["frame_wh"] == [200, 100]
    padded, pnote = crop_frame_to_zone(frame, zone, pad=0.1)
    assert padded.shape == (60, 120, 3) and pnote["pad"] == 0.1
    full, _ = crop_frame_to_zone(frame, zone, pad=5.0)
    assert full.shape == (100, 200, 3)
    # 无 shape / None / 假帧 / 过小区域 / 空切片均原样返回
    same, none_note = crop_frame_to_zone(frame, zone, pad=0.0)
    assert same is not frame and none_note
    assert crop_frame_to_zone(None, zone) == (None, {})
    sentinel = object()
    sentinel_crop, sentinel_note = crop_frame_to_zone(sentinel, zone)
    assert sentinel_crop is sentinel and sentinel_note == {}

    class _BadShape:
        shape = ("a", "b")

    bad = _BadShape()
    assert crop_frame_to_zone(bad, zone)[0] is bad

    class _BadSlice:
        shape = (100, 200, 3)

        def __getitem__(self, item: Any) -> Any:
            raise TypeError("no slice")

    bs = _BadSlice()
    assert crop_frame_to_zone(bs, zone)[0] is bs

    class _EmptySlice:
        shape = (100, 200, 3)

        def __getitem__(self, item: Any) -> Any:
            return SimpleNamespace(size=0)

    es = _EmptySlice()
    assert crop_frame_to_zone(es, zone)[0] is es
    tiny = WatchZone(space_id="sp", name="小", points=[[0.5, 0.5], [0.505, 0.5], [0.5, 0.505]])
    assert crop_frame_to_zone(frame, tiny, pad=0.0)[1] == {}


def test_zone_helpers_load_refresh_restore_persist_and_cleanup() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-help-"))
    env = _seed(tmp)
    db = env.db
    try:
        settings = _settings(tmp)
        assert has_zone_repository(db) is True
        assert set(ZONE_REPO_METHODS) <= {m for m in dir(db)}
        zone = db.save_zone(WatchZone(space_id=env.space.id, name="窗", kind="window", points=_SQUARE))
        binding = db.save_zone_binding(ZoneBinding(
            zone_id=zone.id, camera_id=env.cam.id, rule_id="window_open",
        ))
        loaded = load_camera_zones(db, env.cam.id, ["window_open", "water_leak"])
        assert loaded == {"window_open": zone}
        assert zone_for_rule(db, env.cam.id, "window_open") == zone
        assert zone_for_rule(db, env.cam.id, "water_leak") is None
        # 停用绑定/区域 → 不生效
        db.save_zone_binding(ZoneBinding(**{**binding.model_dump(), "enabled": False}))
        assert load_camera_zones(db, env.cam.id, ["window_open"]) == {}
        assert zone_for_rule(db, env.cam.id, "window_open") is None
        db.save_zone_binding(binding)
        db.save_zone(WatchZone(**{**zone.model_dump(), "enabled": False}))
        assert zone_for_rule(db, env.cam.id, "window_open") is None
        db.save_zone(zone)

        # 状态持久化开关与恢复（只恢复 schedule 规则）
        obj_rule = EventRule(id="obj", name="obj", trigger_mode=TriggerMode.OBJECT)
        runtimes = {
            "window_open": SimpleNamespace(rule=env.rule, last_verdict=None),
            "obj": SimpleNamespace(rule=obj_rule, last_verdict=None),
        }
        assert persist_rule_verdict(db, settings, env.cam.id, "window_open", zone.id, True) is True
        assert persist_rule_verdict(db, settings, env.cam.id, "obj", "", True) is True
        assert persist_rule_verdict(
            db, _settings(tmp, rule_state_persist=False), env.cam.id, "x", "", False
        ) is False
        restore_rule_verdicts(db, settings, env.cam.id, runtimes)
        assert runtimes["window_open"].last_verdict is True
        assert runtimes["obj"].last_verdict is None
        render_off = _settings(tmp, rule_state_persist=False)
        runtimes2 = {"window_open": SimpleNamespace(rule=env.rule, last_verdict=None)}
        restore_rule_verdicts(db, render_off, env.cam.id, runtimes2)
        assert runtimes2["window_open"].last_verdict is None

        # 写入失败只告警不抛
        class _BoomSave:
            def __getattr__(self, name: str) -> Any:
                if name == "save_zone_state":
                    def _raise(_state: Any) -> Any:
                        raise RuntimeError("disk full")
                    return _raise
                return getattr(db, name)

        assert persist_rule_verdict(_BoomSave(), settings, env.cam.id, "r", "", False) is False
        assert restore_rule_verdicts(
            _BoomSave(), settings, env.cam.id,
            {"window_open": SimpleNamespace(rule=env.rule, last_verdict=None)},
        ) is None

        # 健康统计
        health = zone_health(db)
        assert health["available"] is True and health["zones"] == 1
        assert health["bindings"] == 1 and health["states"] == 2 and health["error"] == ""
        # 清理规则/摄像头
        cleanup_rule_zones(db, "window_open")
        assert db.list_zone_bindings() == []
        assert db.get_zone_state(env.cam.id, "window_open") is None
        assert db.get_zone_state(env.cam.id, "obj") is not None  # 其它规则状态不受影响
        db.save_zone_binding(binding)
        db.save_zone_state(ZoneState(camera_id=env.cam.id, rule_id="window_open", zone_id=zone.id))
        cleanup_camera_zones(db, env.cam.id)
        assert db.list_zone_bindings() == [] and db.list_zone_states() == []
        assert zone_for_rule(db, env.cam.id, "window_open") is None
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- worker 集成
def _wait_until(pred: Any, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_schedule_worker_zone_crop_persist_restore_and_flip() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-worker-"))
    env = _seed(tmp)
    db = env.db
    try:
        settings = _settings(tmp, zone_roi_pad=0.0, zone_roi_enabled=True, rule_state_persist=True)
        rule = EventRule(
            id="window_open", name="窗户未关", trigger_mode=TriggerMode.SCHEDULE,
            idle_interval_s=0.05, window_s=0.0, vlm_max_frames=1,
            cooldown_s=0.0, confidence_threshold=0.5, save_evidence=False,
        )
        zone = db.save_zone(WatchZone(space_id=env.space.id, name="窗", kind="window", points=_SQUARE))
        db.save_zone_binding(ZoneBinding(zone_id=zone.id, camera_id=env.cam.id, rule_id=rule.id))

        vlm1 = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "窗扇打开"}])
        w1 = CameraWorker(
            env.cam, [rule], settings, db, StubDetector([]), vlm1,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        w1.start()
        try:
            assert _wait_until(lambda: len(db.list_incidents()) >= 1), "首次判定应产生 window_open 事件"
        finally:
            w1.stop()
        inc = [i for i in db.list_incidents() if i.rule_id == rule.id][0]
        gate_zone = inc.evidence["gates"]["zone"]
        assert gate_zone["zone_id"] == zone.id and gate_zone["zone_kind"] == "window"
        assert gate_zone["crop_px"] == [160, 90, 480, 270]
        assert vlm1.frames_seen[0][0].shape[:2] == (180, 320)
        state = db.get_zone_state(env.cam.id, rule.id)
        assert state is not None and state.last_verdict is True and state.zone_id == zone.id

        # 重启 worker：恢复 last_verdict=True，首判仍命中不重复告警
        vlm2 = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "仍开着"}])
        w2 = CameraWorker(
            env.cam, [rule], settings, db, StubDetector([]), vlm2,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        assert w2.runtimes[rule.id].last_verdict is True
        w2.start()
        try:
            assert _wait_until(lambda: vlm2.calls >= 1), "重启后应至少完成一次 VLM 判定"
        finally:
            w2.stop()
        assert len(db.list_incidents()) == 1, "已持久化命中状态，重复命中不应再告警"

        # 状态翻转 True→False → 派发 window_open_recovered
        vlm3 = StubVlm([{"is_event": False, "confidence": 0.9, "reason": "窗扇关闭"}])
        w3 = CameraWorker(
            env.cam, [rule], settings, db, StubDetector([]), vlm3,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        w3.start()
        try:
            assert _wait_until(
                lambda: any(i.incident_type == "window_open_recovered" for i in db.list_incidents())
            ), "状态翻转应派发恢复事件"
        finally:
            w3.stop()
        assert db.get_zone_state(env.cam.id, rule.id).last_verdict is False

        # 关闭阈值持久化：新 worker 不恢复状态（首判 False 不产生恢复事件）
        off = _settings(tmp, rule_state_persist=False)
        vlm4 = StubVlm([{"is_event": False, "confidence": 0.9, "reason": "仍关着"}])
        w4 = CameraWorker(
            env.cam, [rule], off, db, StubDetector([]), vlm4,
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        assert w4.runtimes[rule.id].last_verdict is None
        assert w4.runtimes[rule.id].zone_id_applied == zone.id
        w4.stop()
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- REST API
def test_zone_api_crud_bindings_states_guards_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-api-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(s))
    try:
        sp = client.post("/api/spaces", json={"name": "客厅"}).json()
        sp2 = client.post("/api/spaces", json={"name": "卧室"}).json()
        cam = client.post("/api/cameras", json={
            "name": "客厅-东", "space_id": sp["id"], "source_type": "direct",
            "pull_url": "rtsp://127.0.0.1/live",
        }).json()
        cam2 = client.post("/api/cameras", json={
            "name": "卧室-南", "space_id": sp2["id"], "source_type": "direct",
            "pull_url": "rtsp://127.0.0.1/live2",
        }).json()
        rules = {r["id"]: r for r in client.get("/api/rules").json()}
        rule_id = "window_open" if "window_open" in rules else next(iter(rules))

        # 创建区域：空间/名称/坐标校验
        assert client.post("/api/zones", json={
            "name": "窗", "space_id": "ghost", "kind": "window", "points": _SQUARE,
        }).status_code == 400
        assert client.post("/api/zones", json={
            "name": "窗", "space_id": sp["id"], "kind": "door", "points": _SQUARE,
        }).status_code == 422
        assert client.post("/api/zones", json={
            "name": "窗", "space_id": sp["id"], "points": _SQUARE[:2],
        }).status_code == 422
        r = client.post("/api/zones", json={
            "name": "客厅窗", "space_id": sp["id"], "kind": "window",
            "points": _SQUARE, "description": "左侧推拉窗",
        })
        assert r.status_code == 200, r.text
        zone = r.json()
        assert zone["kind"] == "window" and len(zone["points"]) == 4
        dup = client.post("/api/zones", json={
            "name": "客厅窗", "space_id": sp["id"], "kind": "window", "points": _SQUARE,
        })
        assert dup.status_code == 400 and "同名" in dup.json()["detail"]
        assert [z["id"] for z in client.get("/api/zones").json()] == [zone["id"]]
        assert client.get("/api/zones", params={"space_id": sp2["id"]}).json() == []
        r = client.put(f"/api/zones/{zone['id']}", json={"name": "客厅窗2", "enabled": False})
        assert r.status_code == 200 and r.json()["name"] == "客厅窗2" and r.json()["enabled"] is False
        assert client.put(f"/api/zones/{zone['id']}", json={"kind": "bad"}).status_code == 400
        assert client.put("/api/zones/ghost", json={"name": "x"}).status_code == 404
        client.put(f"/api/zones/{zone['id']}", json={"enabled": True})

        # 绑定：引用校验、空间一致、唯一
        assert client.post("/api/zone-bindings", json={
            "zone_id": "ghost", "camera_id": cam["id"], "rule_id": rule_id,
        }).status_code == 400
        assert client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": "ghost", "rule_id": rule_id,
        }).status_code == 400
        assert client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": "ghost",
        }).status_code == 400
        assert client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam2["id"], "rule_id": rule_id,
        }).status_code == 400
        r = client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": rule_id,
        })
        assert r.status_code == 200, r.text
        binding = r.json()
        assert client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": rule_id,
        }).status_code == 400
        assert len(client.get("/api/zone-bindings", params={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": rule_id,
        }).json()) == 1
        r = client.put(f"/api/zone-bindings/{binding['id']}", json={"enabled": False})
        assert r.status_code == 200 and r.json()["enabled"] is False
        assert client.put(f"/api/zone-bindings/{binding['id']}", json={"zone_id": "ghost"}).status_code == 400
        assert client.put("/api/zone-bindings/ghost", json={"enabled": False}).status_code == 404
        # 已绑定摄像头时，区域不能改所属空间
        assert client.put(f"/api/zones/{zone['id']}", json={"space_id": sp2["id"]}).status_code == 400

        # 状态：手工写入 → 查询 → 清除 → 绑定删除清状态
        state.db.save_zone_state(ZoneState(
            camera_id=cam["id"], rule_id=rule_id, zone_id=zone["id"], last_verdict=True,
        ))
        rows = client.get("/api/zone-states", params={"camera_id": cam["id"]}).json()
        assert len(rows) == 1 and rows[0]["last_verdict"] is True
        r = client.delete(f"/api/zone-states/{cam['id']}/{rule_id}")
        assert r.status_code == 200 and r.json()["deleted"] is True
        assert client.delete(f"/api/zone-states/{cam['id']}/{rule_id}").json()["deleted"] is False
        state.db.save_zone_state(ZoneState(
            camera_id=cam["id"], rule_id=rule_id, zone_id=zone["id"], last_verdict=False,
        ))
        assert client.delete(f"/api/zone-bindings/{binding['id']}").status_code == 200
        assert client.delete(f"/api/zone-bindings/{binding['id']}").status_code == 404
        assert client.get("/api/zone-states").json() == []

        # 健康段落
        h = client.get("/api/health").json()
        assert h["zones"]["available"] is True and h["zones"]["roi_enabled"] is True
        assert h["zones"]["rule_state_persist"] is True and h["zones"]["zones"] == 1

        # 摄像头删除级联清理绑定与状态
        client.post("/api/zone-bindings", json={
            "zone_id": zone["id"], "camera_id": cam["id"], "rule_id": rule_id,
        })
        state.db.save_zone_state(ZoneState(
            camera_id=cam["id"], rule_id=rule_id, zone_id=zone["id"], last_verdict=True,
        ))
        assert client.delete(f"/api/cameras/{cam['id']}").status_code == 200
        assert client.get("/api/zone-bindings").json() == []
        assert client.get("/api/zone-states").json() == []
        # 空间下仍有关联区域（摄像头已删）：阻止删除空间
        r = client.delete(f"/api/spaces/{sp['id']}")
        assert r.status_code == 400 and "区域" in r.json()["detail"]

        # 规则删除级联清理绑定与状态
        new_rule = client.post("/api/rules", json={
            "name": "窗户2", "trigger_mode": "schedule", "idle_interval_s": 120,
        })
        assert new_rule.status_code == 200, new_rule.text
        nrid = new_rule.json()["id"]
        cam3 = client.post("/api/cameras", json={
            "name": "客厅-西", "space_id": sp2["id"], "source_type": "direct",
            "pull_url": "rtsp://127.0.0.1/live3",
        }).json()
        zone2 = client.post("/api/zones", json={
            "name": "卧室窗", "space_id": sp2["id"], "kind": "window", "points": _SQUARE,
        }).json()
        assert client.post("/api/zone-bindings", json={
            "zone_id": zone2["id"], "camera_id": cam3["id"], "rule_id": nrid,
        }).status_code == 200
        state.db.save_zone_state(ZoneState(camera_id=cam3["id"], rule_id=nrid, last_verdict=True))
        assert client.delete(f"/api/rules/{nrid}").status_code == 200
        assert client.get("/api/zone-bindings", params={"rule_id": nrid}).json() == []
        assert client.get("/api/zone-states", params={"camera_id": cam3["id"]}).json() == []

        # 删除区域后空间可删除（先删摄像头）
        assert client.delete(f"/api/zones/{zone['id']}").status_code == 200
        assert client.delete(f"/api/zones/{zone['id']}").status_code == 404
        assert client.delete(f"/api/cameras/{cam3['id']}").status_code == 200
        assert client.delete(f"/api/spaces/{sp['id']}").status_code == 200
    finally:
        client.close()
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 降级/配置
def test_zones_degrade_without_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-degrade-"))
    inner = Database(str(tmp / "nozone.db"))

    class _NoZoneStorage:
        def __init__(self, wrapped: Any) -> None:
            self._inner = wrapped

        def __getattr__(self, name: str) -> Any:
            if name in ZONE_REPO_METHODS:
                raise AttributeError(name)
            return getattr(self._inner, name)

    wrapped = _NoZoneStorage(inner)
    s = _settings(tmp, db_path=str(tmp / "nozone.db"))
    state = build_state(s, db=wrapped)
    set_state(state)
    try:
        assert has_zone_repository(wrapped) is False
        assert load_camera_zones(wrapped, "c", ["r"]) == {}
        assert zone_for_rule(wrapped, "c", "r") is None
        assert persist_rule_verdict(wrapped, s, "c", "r", "", True) is False
        assert zone_health(wrapped)["available"] is False
        assert "ZoneRepository" in zone_health(wrapped)["error"]
        health = _health_payload(state)["zones"]
        assert health["available"] is False and "ZoneRepository" in health["error"]
        # 无仓储能力时清理函数跳过（不访问缺失方法）
        assert cleanup_camera_zones(wrapped, "c") is None
        assert cleanup_rule_zones(object(), "r") is None
        # 区域接口 503，其余功能（空间删除等）不受影响
        from fastapi.testclient import TestClient

        client = TestClient(create_app(s, db=wrapped))
        try:
            r = client.get("/api/zones")
            assert r.status_code == 503 and "ZoneRepository" in r.json()["detail"]
            sp = client.post("/api/spaces", json={"name": "空空间"}).json()
            assert client.delete(f"/api/spaces/{sp['id']}").status_code == 200
        finally:
            client.close()
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_zones_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-zones-cfg-"))
    try:
        monkeypatch.delenv("CAMWATCH_ZONE_ROI_ENABLED", raising=False)
        monkeypatch.delenv("CAMWATCH_ZONE_ROI_PAD", raising=False)
        monkeypatch.delenv("CAMWATCH_RULE_STATE_PERSIST", raising=False)
        s = _settings(tmp)
        assert s.zone_roi_enabled is True
        assert abs(s.zone_roi_pad - 0.1) < 1e-9
        assert s.rule_state_persist is True
        monkeypatch.setenv("CAMWATCH_ZONE_ROI_ENABLED", "0")
        monkeypatch.setenv("CAMWATCH_ZONE_ROI_PAD", "0.5")
        monkeypatch.setenv("CAMWATCH_RULE_STATE_PERSIST", "0")
        s2 = _settings(tmp)
        assert s2.zone_roi_enabled is False and abs(s2.zone_roi_pad - 0.5) < 1e-9
        assert s2.rule_state_persist is False
        monkeypatch.setenv("CAMWATCH_ZONE_ROI_PAD", "1.5")
        with pytest.raises(Exception):
            _settings(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
