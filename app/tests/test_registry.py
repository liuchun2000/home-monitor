"""组件注册点验收：五类内置实现 + 第三方 entry_points 注入（B2/B3）。"""

from __future__ import annotations

import importlib
import importlib.metadata
import subprocess
import sys
import tempfile
from pathlib import Path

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
        "class FakePluginDetector:\n"
        "    def detect(self, frame):\n"
        "        return [Detection('person', 0.9)]\n"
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
        assert type(state.detector).__name__ == "FakePluginDetector"
        assert state.detector.detect(None) == [Detection("person", 0.9)]
    finally:
        state.shutdown()
    passed.append("外部 entry_points 检测器被 build_state 装配")


def test_builtin_defaults_registered() -> None:
    """六类组件的默认实现均已注册，且解析默认实现不加载重依赖。"""
    assert set(registry.DEFAULT_IMPL) == {
        "detector", "vlm", "pose", "face", "notifier", "face_gate",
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
        "    pass\n"
        "class FakeFace:\n"
        "    pass\n"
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
        assert type(state.vlm_executor.inner).__name__ == "FakeVlm"
        assert type(state.pose).__name__ == "FakePose"
        assert type(state.face).__name__ == "FakeFace"
        assert type(state.notifier._inner).__name__ == "FakeNotifier"
        assert type(state.face_gate_policy).__name__ == "FakeFaceGate"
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
        assert isinstance(state.vlm_executor.inner, VlmClient)
        assert isinstance(state.notifier._inner, NoopNotifier)
        assert state.face is None
        assert isinstance(state.face_gate_policy, ThreeBandPolicy)
    finally:
        state.shutdown()
    passed.append("未知实现记录错误并退回默认/关闭")


def main() -> None:
    test_builtin_detector_resolve()
    test_register_and_unknown_impl()
    test_builtin_defaults_registered()
    print("ALL PASS: 组件注册点")


if __name__ == "__main__":
    main()
