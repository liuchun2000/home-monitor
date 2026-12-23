"""组件注册点验收：内置实现 + 第三方 entry_points 注入检测器（B2）。"""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
import tempfile
from pathlib import Path

import pytest

from camwatch import registry
from camwatch.api.deps import build_state
from camwatch.config import Settings
from camwatch.vision.detector import Detection, YoloDetector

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


def main() -> None:
    test_builtin_detector_resolve()
    test_register_and_unknown_impl()
    print("ALL PASS: 组件注册点")


if __name__ == "__main__":
    main()
