"""P2 复评第 1-5 项修复的回归验收。

覆盖：
  1. 演示模式健康接口 stream 实现如实报告 synthetic，不被 stream_impl 误导；
  2. 契约解析/校验统一入口 + 默认实现也失败时的优雅降级；
  3. py.typed 随包分发；
  5. 无 isinstance(YoloDetector) 耦合 + camwatch.plugins 门面无 skimage 导入副作用。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

import camwatch  # noqa: E402
from camwatch import registry  # noqa: E402
from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.vision.detector import Detection  # noqa: E402


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


class PlainDetector:
    def detect(self, frame: Any) -> list[Detection]:
        return []


def test_stub_stream_impl_reports_synthetic(monkeypatch: pytest.MonkeyPatch) -> None:
    """演示模式固定合成流，健康接口不得显示未生效的 stream_impl。"""
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    monkeypatch.setenv("CAMWATCH_STREAM_IMPL", "__unused_stream__")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-stub-stream-"))
    state = build_state(_settings(tmp))
    try:
        comp = state.component_status()
        assert comp["impls"]["stream"] == "synthetic"
        assert comp["contracts"]["stream"] == registry.CONTRACT_VERSION
        assert "stream" not in comp["errors"]
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_unified_registry_checked_entrypoints() -> None:
    """resolve_checked / build_component_info / build_component 共用契约校验。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-checked-"))
    try:
        s = _settings(tmp)
        info = registry.resolve_checked("detector", "yolo")
        assert info.name == "yolo" and info.contract == registry.CONTRACT_VERSION
        assert callable(info.factory)

        comp, declared, name = registry.build_component_info("detector", "", s)
        assert name == "yolo" and declared == registry.CONTRACT_VERSION
        assert hasattr(comp, "detect")

        comp2, declared2 = registry.build_component("detector", "", s)
        assert declared2 == registry.CONTRACT_VERSION
        assert hasattr(comp2, "detect")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_fallback_default_failure_degrades_without_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第三方实现与默认实现都构造失败时记错并关闭组件，不使启动崩溃。"""

    def broken(settings: Any) -> Any:
        raise RuntimeError("broken plugin")

    def broken_default(settings: Any) -> Any:
        raise RuntimeError("broken default")

    registry.register("detector", "__broken_ext__", broken)
    orig_default = registry._BUILTIN["detector"]["yolo"]
    registry._BUILTIN["detector"]["yolo"] = broken_default
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "__broken_ext__")
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fallback-fail-"))
    try:
        state = build_state(_settings(tmp))
        assert state.detector is None
        comp = state.component_status()
        assert comp["impls"]["detector"] is None
        assert "默认实现 yolo 亦不可用" in comp["errors"]["detector"]
    finally:
        registry._BUILTIN["detector"].pop("__broken_ext__", None)
        registry._BUILTIN["detector"]["yolo"] = orig_default
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_py_typed_present() -> None:
    """PEP 561 标记随包提供，第三方插件可获得类型提示。"""
    assert (Path(camwatch.__file__).parent / "py.typed").is_file()


def test_track_factory_not_coupled_to_concrete_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """track_factory 按装配出的实现语义注入，不对 YoloDetector 做 isinstance 判断。"""
    registry.register("detector", "__third_party_det__", lambda s: PlainDetector())
    monkeypatch.setenv("CAMWATCH_DETECTOR_IMPL", "__third_party_det__")
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-track-factory-"))
    try:
        external = build_state(_settings(tmp))
        assert external.supervisor.track_factory is None
    finally:
        registry._BUILTIN["detector"].pop("__third_party_det__", None)
        external.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)

    monkeypatch.delenv("CAMWATCH_DETECTOR_IMPL", raising=False)
    tmp2 = Path(tempfile.mkdtemp(prefix="camwatch-track-default-"))
    builtin = build_state(_settings(tmp2))
    try:
        factory = builtin.supervisor.track_factory
        assert factory is not None
        assert hasattr(factory(), "track")
    finally:
        builtin.shutdown()
        shutil.rmtree(tmp2, ignore_errors=True)


def test_plugins_facade_import_has_no_skimage_patch() -> None:
    """导入 camwatch.plugins 门面不打 skimage 全局补丁；构造识别器时才按需打。"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    code = """
import sys, types
tr = types.ModuleType('skimage.transform')
class SimilarityTransform:
    @staticmethod
    def estimate(*a, **kw):
        pass
    @staticmethod
    def from_estimate(*a, **kw):
        pass
tr.SimilarityTransform = SimilarityTransform
sk = types.ModuleType('skimage')
sk.transform = tr
sys.modules['skimage'] = sk
sys.modules['skimage.transform'] = tr
import camwatch.plugins
assert not getattr(SimilarityTransform.estimate, '_camwatch_patched', False)
from camwatch.vision.face.skimage_compat import _patch_skimage_similarity_estimate
_patch_skimage_similarity_estimate()
assert getattr(SimilarityTransform.estimate, '_camwatch_patched', False)
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode == 0, result.stderr
