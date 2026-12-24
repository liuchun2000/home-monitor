"""契约 1.5 多实现/热插拔：failover 链、按摄像头覆盖、组件热重载与前端一行一规则。"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from camwatch import registry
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
from camwatch.failover import FailoverChain
from camwatch.guards import ComponentGuard, ComponentGuardError
from camwatch.models import Camera, EventRule, Space
from camwatch.reload import GLOBAL_RELOAD_KINDS, ReloadError, reload_components
from camwatch.storage.sqlite import Database


@pytest.fixture
def cleanup_builtins() -> Any:
    before: dict[str, set[str]] = {k: set(v) for k, v in registry._BUILTIN.items()}
    yield
    for kind, names in list(registry._BUILTIN.items()):
        for name in list(names):
            if name not in before.get(kind, set()):
                names.pop(name, None)


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp_path / "t.db"), evidence_dir=str(tmp_path / "ev"),
        face_dir=str(tmp_path / "faces"), clips_dir=str(tmp_path / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


# --------------------------------------------------------------------------- 测试夹具组件
def _make_detector(tag: str) -> type:
    class _Det:
        def __init__(self, *, fail: bool = False) -> None:
            self.tag = tag
            self.fail = fail
            self.closed = 0

        def detect(self, frame: Any) -> list[Detection]:
            if self.fail:
                raise RuntimeError(f"{self.tag} boom")
            return [Detection("person", 0.9, (0.0, 0.0, 1.0, 1.0), track_id=7)]

        def track(self, frame: Any, *, persist: bool = True) -> list[Detection]:
            return self.detect(frame)

        def close(self) -> None:
            self.closed += 1

    return _Det


def _make_vlm(tag: str) -> type:
    class _Vlm:
        def __init__(self) -> None:
            self.tag = tag
            self.closed = 0

        def analyze(
            self, frames: list[Any], prompt: str, schema: dict[str, Any], *,
            verdict_key: str = "is_event", verdict_value: Any = True,
            confidence_key: str = "confidence", confidence_threshold: float = 0.6,
            reference_frames: list[Any] | None = None,
        ) -> VlmVerdict:
            return VlmVerdict(True, 0.9, tag, {})

        def close(self) -> None:
            self.closed += 1

    return _Vlm


def _make_notifier(tag: str) -> type:
    class _Notifier:
        def __init__(self) -> None:
            self.tag = tag
            self.closed = 0

        def publish(self, incident: Any) -> bool:
            return True

        def close(self) -> None:
            self.closed += 1

    return _Notifier


def _make_policy(tag: str) -> type:
    class _Policy:
        def __init__(self) -> None:
            self.tag = tag
            self.bound: Any = None
            self.closed = 0

        def bind(self, publish: Any) -> None:
            self.bound = publish

        def decide(self, incident: Any, policy: Any) -> NotifyDecision:
            return NotifyDecision(deliver=True, reason=tag)

        def flush_due(self, now_mono: float | None = None) -> int:
            return 0

        def describe(self, camera_id: str, policy: Any) -> dict[str, Any]:
            return {"tag": tag}

        def close(self) -> None:
            self.closed += 1

    return _Policy


def _make_face_gate(tag: str) -> type:
    class _Gate:
        def __init__(self) -> None:
            self.tag = tag
            self.closed = 0

        def decide(self, ctx: Any) -> FaceGateDecision:
            return FaceGateDecision(FaceDecision.KNOWN, passed=False, reason=tag)

        def close(self) -> None:
            self.closed += 1

    return _Gate


def _make_face(tag: str) -> type:
    class _Face:
        def __init__(self) -> None:
            self.tag = tag
            self.closed = 0

        def recognize(self, frame: Any, boxes: Any = None, **kw: Any) -> FaceAssessment:
            return FaceAssessment(faces=0, gallery_size=0, reason=tag)

        def close(self) -> None:
            self.closed += 1

    return _Face


def _make_pose(tag: str) -> type:
    class _Pose:
        def __init__(self) -> None:
            self.tag = tag
            self.closed = 0

        def estimate(self, frame: Any, boxes: Any = None) -> Any:
            return None

        def close(self) -> None:
            self.closed += 1

    return _Pose


def _make_stream(tag: str) -> type:
    class _Stream:
        def __init__(self, settings: Any, camera: Any) -> None:
            self.tag = tag
            self.closed = 0

        def read(self, *, latest: bool = True) -> Any:
            return np.zeros((8, 8, 3), dtype=np.uint8)

        def health(self) -> dict[str, Any]:
            return {"reconnects": 0, "tag": tag}

        def close(self) -> None:
            self.closed += 1

    return _Stream


def _make_tracker(tag: str) -> type:
    class _Tracker:
        def __init__(self, settings: Any, camera: Any) -> None:
            self.tag = tag
            self.closed = 0

        def track(self, frame: Any, *, persist: bool = True) -> list[Detection]:
            return [Detection("person", 0.8, (0.0, 0.0, 2.0, 2.0), track_id=42)]

        def close(self) -> None:
            self.closed += 1

    return _Tracker


def _make_encoder(tag: str) -> type:
    class _Encoder:
        def __init__(self, settings: Any, path: Any, width: int, height: int, fps: int) -> None:
            self.tag = tag
            self.size = (width, height, fps)
            self.closed = 0

        def write(self, frame: Any) -> None:
            return None

        def close(self) -> None:
            self.closed += 1

    return _Encoder


# --------------------------------------------------------------------------- FailoverChain
def test_failover_chain_switches_members_and_tracks_stats() -> None:
    A = _make_detector("A")
    B = _make_detector("B")
    ga = ComponentGuard("detector", A(fail=True), name="a", failure_threshold=1)
    gb = ComponentGuard("detector", B(), name="b", failure_threshold=1)
    chain = FailoverChain("detector", [ga, gb], ["a", "b"])
    hits = chain.detect(object())
    assert len(hits) == 1 and hits[0].track_id == 7
    st = chain.stats()
    assert st["mode"] == "failover" and st["active"] == "b" and st["failovers"] == 1
    assert [m["name"] for m in st["members"]] == ["a", "b"]

    # 主实现已熔断（open）：call_checked 抛 circuit_open，仍直接走备用
    hits2 = chain.track(object())
    assert hits2[0].track_id == 7
    assert chain.stats()["failovers"] == 1

    # 全部失败 → failover_exhausted
    C = _make_detector("C")
    gc = ComponentGuard("detector", C(fail=True), name="c", failure_threshold=5)
    chain2 = FailoverChain("detector", [gc], ["c"])
    with pytest.raises(ComponentGuardError) as ei:
        chain2.detect(object())
    assert ei.value.code == "failover_exhausted"
    assert "c:" in chain2.stats()["last_error"]

    # 非调用属性代理到第一个成员；close 逐个关闭
    class WithAttr:
        flag = 5

    chain3 = FailoverChain("detector", [WithAttr()])
    assert chain3.flag == 5
    closed: list[int] = []

    class Closer:
        def detect(self, frame: Any) -> list[Detection]:
            return []

        def close(self) -> None:
            closed.append(1)

    chain4 = FailoverChain("detector", [Closer(), Closer()])
    chain4.close()
    assert closed == [1, 1]
    with pytest.raises(ValueError):
        FailoverChain("detector", [])


def test_failover_return_violation_triggers_failover() -> None:
    B = _make_detector("B")

    class BadReturn:
        def detect(self, frame: Any) -> Any:
            return "oops"

    ga = ComponentGuard("detector", BadReturn(), name="bad", failure_threshold=5)
    gb = ComponentGuard("detector", B(), name="b", failure_threshold=5)
    chain = FailoverChain("detector", [ga, gb], ["bad", "b"])
    assert chain.detect(None)[0].track_id == 7
    assert chain.stats()["active"] == "b"


# --------------------------------------------------------------------------- build_state failover
def test_build_state_failover_for_detector_and_vlm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    D_bad, D_good = _make_detector("bad"), _make_detector("good")
    registry.register("detector", "__fo_bad__", lambda s: D_bad(fail=True))
    registry.register("detector", "__fo_good__", lambda s: D_good())
    V = _make_vlm("v")
    registry.register("vlm", "__fo_vlm__", lambda s: V())
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPLS", "__fo_bad__,__fo_good__")
    monkeypatch.setenv("CAMWATCH_VLM_IMPL", "__fo_vlm__")
    settings = _settings(tmp_path)
    state = build_state(settings)
    try:
        assert isinstance(state.detector, FailoverChain)
        st = state.detector.stats()
        assert st["mode"] == "failover" and st["name"] == "__fo_bad__,__fo_good__"
        # 主检测器每次都抛错 → 链切到备用并返回结果
        assert state.detector.detect(np.zeros((4, 4, 3), dtype=np.uint8))
        assert state.detector.stats()["active"] == "__fo_good__"
        comp = state.component_status()
        assert comp["impls"]["detector"] == "__fo_bad__,__fo_good__"
        assert comp["guards"]["detector"]["mode"] == "failover"
        assert len(comp["validation"]["detector"]["members"]) == 2
        assert comp["sources"]["detector"]["members"]
    finally:
        state.shutdown()


def test_failover_invalid_config_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "yolo")
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPLS", "a,b")
    with pytest.raises(ValueError, match="互斥"):
        build_state(_settings(tmp_path))


# --------------------------------------------------------------------------- 按摄像头覆盖
def test_camera_overrides_validation_and_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    from camwatch.overrides import camera_override, validate_camera_overrides

    registry.register("stream", "__ov_stream__", lambda s, c: _make_stream("ov")(s, c))
    assert validate_camera_overrides({"stream": "__ov_stream__"}) == {"stream": "__ov_stream__"}
    with pytest.raises(ValueError, match="不支持按摄像头覆盖"):
        validate_camera_overrides({"detector": "__ov_stream__"})
    with pytest.raises(ValueError, match="不能为空"):
        validate_camera_overrides({"stream": " "})
    with pytest.raises(ValueError, match="不可用"):
        validate_camera_overrides({"stream": "no_such_impl"})
    assert validate_camera_overrides(None) == {}
    cam = Camera(space_id="s1", name="c", component_overrides={"stream": "__ov_stream__"})
    assert camera_override(cam, "stream") == "__ov_stream__"
    assert camera_override(cam, "tracker") == ""
    assert camera_override(object(), "stream") == ""

    monkeypatch.setenv("CAMWATCH_STUB", "1")
    settings = _settings(tmp_path)
    state = build_state(settings)
    set_state(state)
    try:
        with TestClient(create_app(settings)) as client:
            bad_kind = client.post("/api/cameras", json={
                "space_id": "", "name": "x", "component_overrides": {"vlm": "yolo"},
            })
            assert bad_kind.status_code == 400
            bad_impl = client.post("/api/cameras", json={
                "space_id": "", "name": "y", "component_overrides": {"stream": "missing"}},
            )
            assert bad_impl.status_code == 400
            ok = client.post("/api/cameras", json={
                "space_id": "", "name": "ok",
                "component_overrides": {"stream": "__ov_stream__"},
            })
            assert ok.status_code == 200
            cam_id = ok.json()["id"]
            assert ok.json()["component_overrides"] == {"stream": "__ov_stream__"}
            bad_update = client.put(f"/api/cameras/{cam_id}", json={
                "component_overrides": {"tracker": "missing"},
            })
            assert bad_update.status_code == 400
            good_update = client.put(f"/api/cameras/{cam_id}", json={
                "component_overrides": {"stream": "__ov_stream__"},
            })
            assert good_update.status_code == 200
    finally:
        state.shutdown()
        set_state(None)


def test_worker_uses_per_camera_stream_tracker_and_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    Stream = _make_stream("s")
    Tracker = _make_tracker("t")
    FaceGate = _make_face_gate("g")
    Face = _make_face("f")
    registry.register("stream", "__ov_s__", lambda s, c: Stream(s, c))
    registry.register("tracker", "__ov_t__", lambda s, c: Tracker(s, c))
    registry.register("face_gate", "__ov_g__", lambda s: FaceGate())
    registry.register("face", "__ov_f__", lambda s: Face())

    settings = _settings(tmp_path, face_enabled=True)
    db = Database(str(tmp_path / "w.db"))
    cam = Camera(
        space_id="s1", name="客厅", pull_url="synthetic://",
        track_enabled=True,
        rules=[{"rule_id": "r1", "enabled": True, "overrides": {}}],
        component_overrides={
            "stream": "__ov_s__", "tracker": "__ov_t__",
            "face_gate": "__ov_g__", "face": "__ov_f__",
        },
    )
    rule = EventRule(id="r1", name="测试", use_face=True, enabled=True)
    db.save_space(Space(id="s1", name="默认"))
    db.save_camera(cam)
    db.save_rule(rule)
    global_gate = ComponentGuard("face_gate", _make_face_gate("global")(), name="global")
    global_face = ComponentGuard("face", _make_face("global")(), name="global")
    from camwatch.pipeline.supervisor import Supervisor
    from camwatch.vision.detector import StubDetector
    from camwatch.vision.vlm import StubVlm

    sup = Supervisor(
        settings, db, StubDetector(), StubVlm([]),
        face=global_face, face_gate_policy=global_gate,
    )
    try:
        sup.sync(autostart=False)
        w = sup.workers[cam.id]
        assert isinstance(w._stream, ComponentGuard)
        assert type(w._stream.inner).__name__ == "_Stream" and w._stream.inner.tag == "s"
        assert type(w._track_detector.inner).__name__ == "_Tracker"
        assert w.face_gate_policy.inner.tag == "g"
        assert w.face.inner.tag == "f"
        # 保存摄像头改为另一覆盖 → 签名变化触发重建，新 worker 用新实现
        cam.component_overrides = {"stream": "__ov_s__", "face_gate": "__ov_g__"}
        db.save_camera(cam)
        old_worker = w
        sup.sync(autostart=False)
        new_w = sup.workers[cam.id]
        assert new_w is not old_worker
        assert old_worker.face.inner.tag == "f"
        assert new_w.face.inner.tag == "global"
        assert new_w.face is global_face
        # 覆盖不可用（注册中间态模拟失效）→ 回退全局并告警
        cam.component_overrides = {"face_gate": "__gone__"}
        db.save_camera(cam)
        sup.sync(autostart=False)
        assert sup.workers[cam.id].face_gate_policy is global_gate
    finally:
        sup.stop_all()
        db.close()


def test_recording_manager_clip_encoder_camera_override(
    tmp_path: Path, cleanup_builtins: Any
) -> None:
    Enc = _make_encoder("e")
    registry.register("clip_encoder", "__ov_e__", lambda s, p, w, h, fps: Enc(s, p, w, h, fps))

    class FakeDb:
        def get_camera(self, camera_id: str) -> Any:
            if camera_id == "c1":
                return Camera(
                    id="c1", space_id="s", name="n",
                    component_overrides={"clip_encoder": "__ov_e__"},
                )
            return None

    settings = _settings(tmp_path, clips_enabled=True)
    from camwatch.recording import RecordingManager

    mgr = RecordingManager(settings, FakeDb())
    factory = mgr._encoder_factory_for("c1")
    enc = factory(Path(tmp_path) / "a.mp4", 64, 48, 5)
    assert isinstance(enc, ComponentGuard) and enc.inner.tag == "e"
    assert enc.size == (64, 48, 5)  # 属性代理
    enc.close()
    assert enc.inner.closed == 1
    base = mgr._encoder_factory_for("other")
    assert base is mgr._encoder_factory


# --------------------------------------------------------------------------- 组件热重载
def test_reload_components_swaps_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    A, B = _make_detector("A"), _make_detector("B")
    created: dict[str, list[Any]] = {"A": [], "B": []}

    def build_a(settings: Any) -> Any:
        inst = A()
        created["A"].append(inst)
        return inst

    def build_b(settings: Any) -> Any:
        inst = B()
        created["B"].append(inst)
        return inst

    registry.register("detector", "__rl_a__", build_a)
    registry.register("detector", "__rl_b__", build_b)
    V1, V2 = _make_vlm("v1"), _make_vlm("v2")
    v_created: dict[str, list[Any]] = {"v1": [], "v2": []}

    def build_v1(settings: Any) -> Any:
        inst = V1()
        v_created["v1"].append(inst)
        return inst

    def build_v2(settings: Any) -> Any:
        inst = V2()
        v_created["v2"].append(inst)
        return inst

    registry.register("vlm", "__rl_v1__", build_v1)
    registry.register("vlm", "__rl_v2__", build_v2)
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "__rl_a__")
    monkeypatch.setenv("CAMWATCH_VLM_IMPL", "__rl_v1__")
    settings = _settings(tmp_path)
    state = build_state(settings)
    try:
        assert state.detector.inner.tag == "A"
        old_a = state.detector.inner
        old_v1 = state.vlm_executor.inner.inner
        # 原子失败：一个目标构造失败 → 其它已构建的新组件也不生效且被关闭
        with pytest.raises(ReloadError):
            reload_components(state, {"detector": "__rl_b__", "vlm": "__missing__"})
        assert state.detector.inner.tag == "A" and old_a.closed == 0
        assert created["B"] and created["B"][-1].closed == 1
        assert settings.detector_impl == "__rl_a__"

        report = reload_components(state, {"detector": "__rl_b__", "vlm": "__rl_v2__"})
        assert report["ok"] is True and set(report["reloaded"]) == {"detector", "vlm"}
        assert state.detector.inner.tag == "B"
        assert state.vlm_executor.inner.inner.tag == "v2"
        assert old_a.closed == 1, "旧组件应在热重载后被关闭"
        assert old_v1.closed == 1
        assert settings.detector_impl == "__rl_b__" and settings.vlm_impl == "__rl_v2__"
        assert state.component_status()["impls"]["detector"] == "__rl_b__"
        assert state.component_status()["validation"]["vlm"]["ok"] is True
        assert state.component_status()["guards"]["detector"]["name"] == "__rl_b__"

        # 未知 kind 拒绝
        with pytest.raises(ReloadError, match="不支持热重载"):
            reload_components(state, {"stream": "__rl_a__"})
        with pytest.raises(ReloadError, match="不支持热重载"):
            reload_components(state, None, ["stream"])
        # detector 多实现（list）→ failover 链
        report = reload_components(state, {"detector": ["__rl_a__", "__rl_b__"]})
        assert isinstance(state.detector, FailoverChain)
        assert state.detector.stats()["name"] == "__rl_a__,__rl_b__"
        assert settings.detector_impls == "__rl_a__,__rl_b__" and settings.detector_impl == ""
        # 恢复单实现
        reload_components(state, {"detector": "__rl_a__"})
        assert state.detector.inner.tag == "A" and settings.detector_impls == ""
        # 未启用的 pose/face 默认跳过；带显式实现时启用
        skipped = reload_components(state, None, ["pose"])
        assert skipped["skipped"]["pose"] == "disabled" and "pose" not in skipped["reloaded"]
        pose_cls = _make_pose("pose")
        registry.register("pose", "__rl_pose__", lambda s: pose_cls())
        rep = reload_components(state, {"pose": "__rl_pose__"})
        assert state.pose is not None and state.supervisor.pose is state.pose
        assert settings.pose_enabled is True and "pose" in rep["reloaded"]
    finally:
        state.shutdown()


def test_reload_notifier_and_notify_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    N1, N2 = _make_notifier("n1"), _make_notifier("n2")
    n_created: dict[str, list[Any]] = {"n1": [], "n2": []}

    def build_n1(s: Any) -> Any:
        inst = N1()
        n_created["n1"].append(inst)
        return inst

    def build_n2(s: Any) -> Any:
        inst = N2()
        n_created["n2"].append(inst)
        return inst

    registry.register("notifier", "__rl_n1__", build_n1)
    registry.register("notifier", "__rl_n2__", build_n2)
    P1, P2 = _make_policy("p1"), _make_policy("p2")
    registry.register("notify_policy", "__rl_p1__", lambda s: P1())
    registry.register("notify_policy", "__rl_p2__", lambda s: P2())
    monkeypatch.setenv("CAMWATCH_NOTIFIER_IMPL", "__rl_n1__")
    monkeypatch.setenv("CAMWATCH_NOTIFY_POLICY_IMPL", "__rl_p1__")
    state = build_state(_settings(tmp_path))
    try:
        assert state.policy_notifier is not None
        assert state.policy_notifier._inner.inner.tag == "n1"
        assert state.policy_notifier._engine.inner.tag == "p1"
        old_n1 = state.policy_notifier._inner.inner
        old_p1 = state.policy_notifier._engine.inner
        rep = reload_components(state, {"notifier": "__rl_n2__", "notify_policy": "__rl_p2__"})
        assert set(rep["reloaded"]) == {"notifier", "notify_policy"}
        assert state.policy_notifier._inner.inner.tag == "n2"
        assert state.policy_notifier._engine.inner.tag == "p2"
        assert state.policy_notifier._engine.inner.bound is not None
        assert old_n1.closed == 1 and old_p1.closed == 1
        # 多通道 fanout 热重载
        rep2 = reload_components(state, {"notifier": ["__rl_n1__", "__rl_n2__"]})
        assert rep2["ok"] is True
        assert type(state.policy_notifier._inner).__name__ == "CompositeNotifier"
        assert state.settings.notifier_impls == "__rl_n1__,__rl_n2__"
        assert state.component_status()["guards"]["notifier"]["mode"] == "fanout"
    finally:
        state.shutdown()


def test_reload_rebuilds_workers_and_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_builtins: Any
) -> None:
    D1, D2 = _make_detector("D1"), _make_detector("D2")
    registry.register("detector", "__rl_w1__", lambda s: D1())
    registry.register("detector", "__rl_w2__", lambda s: D2())
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "__rl_w1__")
    monkeypatch.setenv("CAMWATCH_AUTH_ENABLED", "0")
    settings = _settings(tmp_path, auto_start=True)
    db = Database(str(tmp_path / "r.db"))

    db.save_space(Space(id="s1", name="默认"))
    rule = EventRule(id="rl_rule", name="测试", enabled=True)
    db.save_rule(rule)
    cam = Camera(
        id="rcam", space_id="s1", name="r", pull_url="synthetic://",
        rules=[{"rule_id": "rl_rule", "enabled": True, "overrides": {}}],
    )
    db.save_camera(cam)
    state = build_state(settings, db=db)
    set_state(state)
    try:
        state.supervisor.sync()
        old_worker = state.supervisor.workers["rcam"]
        assert old_worker.detector.inner.tag == "D1"
        client = TestClient(create_app(settings, db=db))
        bad = client.post("/api/admin/components/reload", json={
            "impls": {"detector": "__nope__"},
        })
        assert bad.status_code == 400
        assert state.detector.inner.tag == "D1"
        ok = client.post("/api/admin/components/reload", json={
            "impls": {"detector": "__rl_w2__"}, "kinds": ["detector"],
        })
        assert ok.status_code == 200
        body = ok.json()
        assert body["ok"] is True and body["reloaded"] == ["detector"]
        assert "rcam" in body["workers"]
        new_worker = state.supervisor.workers["rcam"]
        assert new_worker is not old_worker
        assert new_worker.detector is state.detector
        assert state.detector.inner.tag == "D2"
        assert not old_worker._thread or not old_worker._thread.is_alive() or old_worker._stop.is_set()
    finally:
        state.shutdown()
        set_state(None)


# --------------------------------------------------------------------------- 热重载互斥
def test_reload_components_serializes_concurrent_reloads(
    tmp_path: Path, cleanup_builtins: Any
) -> None:
    slow_entered = threading.Event()
    release = threading.Event()
    fast_started = threading.Event()

    def _slow_factory(settings: Any) -> Any:
        slow_entered.set()
        assert release.wait(5), "等待互斥锁释放超时"
        return _make_detector("__rl_slow__")()

    def _fast_factory(settings: Any) -> Any:
        fast_started.set()
        return _make_detector("__rl_fast__")()

    registry.register("detector", "__rl_slow__", _slow_factory)
    registry.register("detector", "__rl_fast__", _fast_factory)
    state = build_state(_settings(tmp_path))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow_future = pool.submit(reload_components, state, {"detector": "__rl_slow__"})
            assert slow_entered.wait(5)
            fast_future = pool.submit(reload_components, state, {"detector": "__rl_fast__"})
            assert not fast_started.wait(0.05), "并发 reload 必须等待同一把组件锁"
            release.set()
            assert slow_future.result(timeout=5)["ok"] is True
            assert fast_future.result(timeout=5)["ok"] is True
        assert state.effective_impls["detector"] == "__rl_fast__"
    finally:
        release.set()
        state.shutdown()


def test_reload_blocks_supervisor_sync(tmp_path: Path, cleanup_builtins: Any) -> None:
    entered = threading.Event()
    release = threading.Event()
    sync_done = threading.Event()

    def _factory(settings: Any) -> Any:
        entered.set()
        assert release.wait(5), "等待互斥锁释放超时"
        return _make_detector("__rl_gate__")()

    registry.register("detector", "__rl_gate__", _factory)
    state = build_state(_settings(tmp_path))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reload_future = pool.submit(reload_components, state, {"detector": "__rl_gate__"})
            assert entered.wait(5)

            def _sync() -> None:
                state.supervisor.sync()
                sync_done.set()

            sync_future = pool.submit(_sync)
            assert not sync_done.wait(0.05), "reload 与按路覆盖/摄像头配置变更的 sync 必须互斥"
            release.set()
            assert reload_future.result(timeout=5)["ok"] is True
            sync_future.result(timeout=5)
        assert sync_done.is_set()
    finally:
        release.set()
        state.shutdown()


def test_reload_releases_lock_on_failure(tmp_path: Path) -> None:
    state = build_state(_settings(tmp_path))
    try:
        with pytest.raises(ReloadError):
            reload_components(state, {"detector": "__rl_missing__"})
        assert state.supervisor.component_lock.acquire(blocking=False)
        state.supervisor.component_lock.release()
    finally:
        state.shutdown()


# --------------------------------------------------------------------------- 前端一行一规则
def test_frontend_camera_rules_one_per_line() -> None:
    root = Path(__file__).resolve().parents[1] / "camwatch" / "web" / "static"
    js = (root / "modules" / "cameras.js").read_text(encoding="utf-8")
    css = (root / "style.css").read_text(encoding="utf-8")
    # 绑定规则拼接不插入行内空格，每个 rule-binding 为独立块（display:flex），事件/冷却/重置同行
    assert ")).join('') || '<span class=\"muted\">无</span>'" in js
    assert ".rule-binding{display:flex;" in css
    assert "align-items:center;flex-wrap:nowrap;gap:4px" in css
    assert "data-camera-rules" in js and "vertical-align:top" in js
