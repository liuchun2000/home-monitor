"""组件注册点验收：五类内置实现 + 第三方 entry_points 注入（B2/B3）。"""

from __future__ import annotations

import importlib
import importlib.metadata
import os
import subprocess
import sys

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
import tempfile
from pathlib import Path
from typing import Any

import pytest

from camwatch import registry
from camwatch.api.deps import build_state
from camwatch.config import Settings
from camwatch.notify import NoopNotifier
from camwatch.pipeline.worker_parts._gate_policy import ThreeBandPolicy
from camwatch.vision.detector import Detection, YoloDetector
from camwatch.vision.vlm import VlmClient

passed: list[str] = []


def test_builtin_detector_resolve() -> None:
    assert "yolo" in registry.available("detector")
    factory = registry.resolve("detector", "", default="yolo")
    detector = factory(
        Settings(
            yolo_model="yolov8n.pt", yolo_conf=0.3, yolo_iou=0.5,
            yolo_device="cpu", auto_start=False,
        )
    )
    assert isinstance(detector, YoloDetector), "默认实现应构造 YoloDetector"
    # 延迟导入：仅解析并构造默认检测器时不应加载 ultralytics（CI 未装 vision extras）
    assert "ultralytics" not in sys.modules
    passed.append("内置 detector.yolo 解析与延迟导入")


def test_register_and_unknown_impl() -> None:
    registry.register("unit_test_kind", "alpha", lambda s: "alpha-instance")
    assert registry.resolve("unit_test_kind", "ALPHA")(None) == "alpha-instance"
    with pytest.raises(LookupError, match="alpha"):
        registry.resolve("unit_test_kind", "missing")
    passed.append("register/resolve 与未知实现报错")


def test_entry_point_detector_in_build_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """外部包通过 entry_points 注册检测器，不改 camwatch 代码即可被 build_state 装配。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-ep-"))
    plugin = tmp / "fake_camwatch_plugin.py"
    plugin.write_text(
        "from camwatch.vision.detector import Detection\n"
        "CLOSED = []\n"
        "class FakePluginDetector:\n"
        "    def detect(self, frame):\n"
        "        return [Detection('person', 0.9)]\n"
        "    def close(self):\n"
        "        CLOSED.append(1)\n"
        "def build_detector(settings):\n"
        "    return FakePluginDetector()\n",
        encoding="utf-8",
    )
    dist_info = tmp / "fake_camwatch_plugin-0.1.dist-info"
    dist_info.mkdir()
    (dist_info / "entry_points.txt").write_text(
        "[camwatch.components]\n"
        "detector.acme = fake_camwatch_plugin:build_detector\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "acme")
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    monkeypatch.syspath_prepend(str(tmp))
    importlib.invalidate_caches()

    assert "acme" in registry.available("detector")
    state = build_state(
        Settings(
            db_path=str(tmp / "ep.db"),
            evidence_dir=str(tmp / "ev"),
            face_dir=str(tmp / "faces"),
            clips_dir=str(tmp / "clips"),
            clips_enabled=False,
            face_enabled=False,
            pose_enabled=False,
            auto_start=False,
            stream_buffer_s=0.0,
        )
    )
    try:
        assert "detector" not in state.component_errors, state.component_errors
        assert type(state.detector.inner).__name__ == "FakePluginDetector"
        assert state.detector.detect(None) == [Detection("person", 0.9)]
        # 第三方 detector 不会被隐式替换成内置 YOLO 跟踪检测器
        assert state.supervisor.track_factory is None
        comp = state.component_status()
        assert comp["impls"]["detector"] == "acme"
        assert "acme" in comp["available"]["detector"]
    finally:
        state.shutdown()
    import fake_camwatch_plugin  # type: ignore[import-not-found]  # noqa: PLC0415
    assert fake_camwatch_plugin.CLOSED == [1], "第三方组件的 close() 应在 shutdown 时被调用"
    passed.append("外部 entry_points 检测器被 build_state 装配并释放")


def test_builtin_defaults_registered() -> None:
    """九类组件（算法六类 + 结构三类）的默认实现均已注册，且解析不加载重依赖。"""
    assert set(registry.DEFAULT_IMPL) == {
        "detector", "vlm", "pose", "face", "notifier", "face_gate", "notify_policy",
        "stream", "tracker", "clip_encoder",
    }
    for kind, name in registry.DEFAULT_IMPL.items():
        assert name in registry.available(kind), f"默认实现 {kind}.{name} 未注册"
    s = Settings(
        db_path=":memory:", evidence_dir=".", face_dir=".", clips_dir=".",
        mqtt_enabled=False, auto_start=False,
    )
    vlm = registry.resolve("vlm", "", default=registry.DEFAULT_IMPL["vlm"])(s)
    assert isinstance(vlm, VlmClient)
    notifier = registry.resolve("notifier", "", default=registry.DEFAULT_IMPL["notifier"])(s)
    assert isinstance(notifier, NoopNotifier)
    gate = registry.resolve("face_gate", "", default=registry.DEFAULT_IMPL["face_gate"])(s)
    assert isinstance(gate, ThreeBandPolicy)
    # 在干净子进程中验收延迟导入，避免受同会话中其他测试已加载模块的影响
    subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from camwatch import registry; "
            "assert not {'ultralytics', 'insightface', 'paho'} & set(sys.modules)",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        check=True,
    )
    passed.append("六类内置默认实现注册与延迟导入")


def _clean_impl_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    for kind in registry.DEFAULT_IMPL:
        monkeypatch.delenv(f"CAMWATCH_{kind.upper()}_IMPL", raising=False)


def test_entry_point_all_component_kinds_in_build_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """外部包可通过 entry_points 一次替换 vlm/pose/face/notifier/face_gate。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-ep-all-"))
    plugin = tmp / "fake_camwatch_all.py"
    plugin.write_text(
        "class FakeVlm:\n"
        "    def analyze(self, *a, **kw):\n"
        "        return None\n"
        "class FakePose:\n"
        "    def estimate(self, frame, boxes=None):\n"
        "        return None\n"
        "class FakeFace:\n"
        "    def recognize(self, frame, boxes=None, *, threshold=None, "
        "reference_top_k=0, min_face_px=None):\n"
        "        return None\n"
        "class FakeNotifier:\n"
        "    def publish(self, *a, **kw):\n"
        "        pass\n"
        "    def close(self):\n"
        "        pass\n"
        "class FakeFaceGate:\n"
        "    def decide(self, ctx):\n"
        "        raise AssertionError('only identity is checked here')\n"
        "def build_vlm(settings): return FakeVlm()\n"
        "def build_pose(settings): return FakePose()\n"
        "def build_face(settings): return FakeFace()\n"
        "def build_notifier(settings): return FakeNotifier()\n"
        "def build_face_gate(settings): return FakeFaceGate()\n",
        encoding="utf-8",
    )
    dist_info = tmp / "fake_camwatch_all-0.1.dist-info"
    dist_info.mkdir()
    (dist_info / "entry_points.txt").write_text(
        "[camwatch.components]\n"
        "vlm.acme = fake_camwatch_all:build_vlm\n"
        "pose.acme = fake_camwatch_all:build_pose\n"
        "face.acme = fake_camwatch_all:build_face\n"
        "notifier.acme = fake_camwatch_all:build_notifier\n"
        "face_gate.acme = fake_camwatch_all:build_face_gate\n",
        encoding="utf-8",
    )

    _clean_impl_env(monkeypatch)
    for kind in ("vlm", "pose", "face", "notifier", "face_gate"):
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", "acme")
    monkeypatch.syspath_prepend(str(tmp))
    importlib.invalidate_caches()

    for kind in ("vlm", "pose", "face", "notifier", "face_gate"):
        assert "acme" in registry.available(kind)
    state = build_state(
        Settings(
            db_path=str(tmp / "ep.db"),
            evidence_dir=str(tmp / "ev"),
            face_dir=str(tmp / "faces"),
            clips_dir=str(tmp / "clips"),
            clips_enabled=False,
            face_enabled=True,
            pose_enabled=True,
            auto_start=False,
            stream_buffer_s=0.0,
        )
    )
    try:
        assert not state.component_errors, state.component_errors
        assert type(state.vlm_executor.inner.inner).__name__ == "FakeVlm"
        assert type(state.pose.inner).__name__ == "FakePose"
        assert type(state.face.inner).__name__ == "FakeFace"
        assert type(state.notifier._inner.inner).__name__ == "FakeNotifier"
        assert type(state.face_gate_policy.inner).__name__ == "FakeFaceGate"
        assert state.supervisor.face_gate_policy is state.face_gate_policy
    finally:
        state.shutdown()
    passed.append("外部 entry_points 的 vlm/pose/face/notifier/face_gate 被 build_state 装配")


def test_unknown_impl_records_error_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """未知实现名写入 component_errors；关键组件退回默认，可选组件置 None。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-ep-bad-"))
    _clean_impl_env(monkeypatch)
    for kind in ("vlm", "notifier", "face", "face_gate"):
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", "no_such_impl")
    state = build_state(
        Settings(
            db_path=str(tmp / "bad.db"),
            evidence_dir=str(tmp / "ev"),
            face_dir=str(tmp / "faces"),
            clips_dir=str(tmp / "clips"),
            clips_enabled=False,
            face_enabled=True,
            pose_enabled=False,
            mqtt_enabled=False,
            auto_start=False,
            stream_buffer_s=0.0,
        )
    )
    try:
        for kind in ("vlm", "notifier", "face", "face_gate"):
            assert kind in state.component_errors
            assert "no_such_impl" in state.component_errors[kind]
        assert isinstance(state.vlm_executor.inner.inner, VlmClient)
        assert isinstance(state.notifier._inner.inner, NoopNotifier)
        assert state.face is None
        assert isinstance(state.face_gate_policy.inner, ThreeBandPolicy)
    finally:
        state.shutdown()
    passed.append("未知实现记录错误并退回默认/关闭")


def test_track_factory_prevents_yolo_bypass() -> None:
    """第三方 detector 无 track() 时关闭跟踪，绝不静默回退到内置 YoloDetector。"""
    import shutil
    from camwatch.db import Database
    from camwatch.models import Camera, EventRule
    from camwatch.pipeline.sampler import CameraWorker
    from camwatch.streaming.synthetic import SyntheticStream
    from camwatch.vision.vlm import StubVlm

    class PlainDetector:
        def detect(self, frame: Any) -> list[Detection]:
            return []

    class TrackDetector(PlainDetector):
        def track(self, frame: Any, *, persist: bool = True) -> list[Detection]:
            return []

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-track-"))
    db = Database(str(tmp / "t.db"))
    s = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        clips_dir=str(tmp / "clips"), track_enabled=True, auto_start=False,
    )
    cam = Camera(space_id="s1", name="客厅", pull_url="synthetic://", track_enabled=True)
    rule = EventRule(id="r1", name="测试")
    try:
        w = CameraWorker(
            cam, [rule], s, db, PlainDetector(), StubVlm([]),
            stream_factory=lambda: SyntheticStream(fps=60),
        )
        assert w.track_enabled is False, "无 track() 且无 track_factory 时应关闭跟踪"
        assert w._track_detector is None
        w.stop()

        w2 = CameraWorker(
            cam, [rule], s, db, PlainDetector(), StubVlm([]),
            stream_factory=lambda: SyntheticStream(fps=60),
            track_factory=lambda: TrackDetector(),
        )
        assert w2.track_enabled is True, "显式注入 track_factory 时应启用跟踪"
        assert isinstance(w2._track_detector, TrackDetector)
        w2.stop()
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_public_plugin_contracts() -> None:
    """公开契约包导出全部六类协议与版本，内部私有模块保持兼容 re-export。"""
    import camwatch.plugins as plugins
    from camwatch.pipeline.worker_parts import _gate_policy

    assert plugins.CONTRACT_VERSION == "1.5"
    assert set(plugins.COMPONENT_KINDS) == set(registry.DEFAULT_IMPL)
    for name in (
        "Detector", "Detection", "TrackableDetector", "VlmAnalyzer", "VlmVerdict",
        "PoseEstimator", "FallAssessment", "FaceRecognizer", "FaceAssessment",
        "FaceLibrary", "supports_face_library",
        "StreamSource", "Tracker", "ClipEncoder",
        "Notifier", "FaceGatePolicy", "FaceGateContext", "FaceGateDecision",
        "FaceGateLog", "FaceDecision",
        "NotifyPolicy", "NotifyDecision",
    ):
        assert hasattr(plugins, name), f"camwatch.plugins 缺少公开契约 {name}"
    assert plugins.FaceGatePolicy is _gate_policy.FaceGatePolicy
    assert plugins.FaceGateContext is _gate_policy.FaceGateContext


def test_health_exposes_component_impls() -> None:
    """/api/health 暴露契约版本、当前生效实现名与每类可用实现列表。"""
    import shutil
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-health-comp-"))
    s = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, auto_start=False,
    )
    state = build_state(s)
    set_state(state)
    try:
        client = TestClient(create_app(s))
        resp = client.get("/api/health")
        assert resp.status_code == 200, resp.text
        comp = resp.json()["components"]
        assert comp["contract_version"] == "1.5"
        assert set(comp["impls"]) == set(registry.DEFAULT_IMPL)
        assert set(comp["available"]) == set(registry.DEFAULT_IMPL)
        for kind, impl in comp["impls"].items():
            # 可选初筛缺依赖/被关闭时为 None（未装配），其余必须落在可用实现列表中
            if impl is not None:
                assert impl in comp["available"][kind], f"{kind}={impl} 未在可用列表中"
        assert comp["impls"]["detector"] == "yolo"
        assert comp["impls"]["face_gate"] == "three_band"
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_component_status_impls_reflect_fallback_and_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """impls 反映真实生效实现：关键组件回退默认名，可选组件失败/关闭为 None。"""
    import shutil
    from camwatch import registry
    from camwatch.api.deps import build_state

    def broken(settings: object) -> object:
        raise RuntimeError("broken plugin")

    registry.register("detector", "__test_broken__", broken)
    registry.register("pose", "__test_broken__", broken)
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "__test_broken__")
    monkeypatch.setenv("CAMWATCH_POSE_IMPL", "__test_broken__")
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-impls-"))
    s = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, auto_start=False,
    )
    state = build_state(s)
    try:
        comp = state.component_status()
        assert comp["impls"]["detector"] == registry.DEFAULT_IMPL["detector"]
        assert comp["impls"]["pose"] is None
        assert comp["impls"]["face"] is None
        assert "detector" in comp["errors"] and "pose" in comp["errors"]
        assert comp["impls"]["face_gate"] == registry.DEFAULT_IMPL["face_gate"]
    finally:
        registry._BUILTIN.get("detector", {}).pop("__test_broken__", None)
        registry._BUILTIN.get("pose", {}).pop("__test_broken__", None)
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    test_builtin_detector_resolve()
    test_register_and_unknown_impl()
    test_builtin_defaults_registered()
    print("ALL PASS: 组件注册点")


if __name__ == "__main__":
    main()
