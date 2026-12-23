"""P1-2 结构扩展点验收：stream / tracker / clip_encoder（契约 1.2）与降级行为。

覆盖：
  1. 三类结构扩展点默认实现注册，契约 1.2，协议 runtime_checkable；
  2. stream 插件经 CAMWATCH_STREAM_IMPL 注入 CameraWorker；不兼容/构造失败退回内置 VideoStream；
  3. tracker 显式实现优先于 detector.track；不兼容时退回既有跟踪选择逻辑；
  4. clip_encoder 插件进入 RecordingManager（跳过 ffmpeg 检查）；不兼容落入 component_errors 并退回 ffmpeg；
  5. /api/health components 覆盖 9 类组件的 impls/contracts；cli --check 覆盖新 kind。

运行：
    cd app && .venv/bin/python -m pytest tests/test_structure_plugins.py -q
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

from camwatch import registry
from camwatch.api.deps import build_state, set_state
from camwatch.cli import _check_plugins
from camwatch.config import Settings
from camwatch.db import Database
from camwatch.models import Camera, EventRule
from camwatch.pipeline.sampler import CameraWorker
from camwatch.plugins import (
    COMPONENT_KINDS,
    ClipEncoder,
    ConfigurableStreamSource,
    StreamHealthConfig,
    StreamSource,
    Tracker,
)
from camwatch.vision.detector import Detection, StubDetector
from camwatch.vision.vlm import StubVlm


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
def use_impl(monkeypatch: pytest.MonkeyPatch):
    """注册测试用结构工厂：清理注册表与对应环境变量。"""
    added: list[tuple[str, str]] = []

    def _use(kind: str, name: str, factory: Any) -> str:
        registry.register(kind, name, factory)
        added.append((kind.lower(), name.lower()))
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", name)
        monkeypatch.delenv("CAMWATCH_STUB", raising=False)
        return name

    yield _use
    for kind, name in added:
        registry._BUILTIN.get(kind, {}).pop(name, None)


class FakeStream:
    def __init__(self, settings: Any, camera: Any) -> None:
        self.settings = settings
        self.camera = camera
        self.closed = 0

    def read(self, *, latest: bool = True) -> Any:
        return None

    def health(self) -> dict[str, Any]:
        return {"reconnects": 0, "last_frame_age_s": 0.0, "buffer_s": 0.0}

    def close(self) -> None:
        self.closed += 1


class FakeTracker:
    def __init__(self, settings: Any, camera: Any) -> None:
        self.settings = settings
        self.camera = camera

    def track(self, frame: Any, *, persist: bool = True) -> list[Detection]:
        return [Detection("person", 0.9, (1, 1, 10, 10), track_id=7)]


class FakeEncoder:
    def __init__(self, path: Any, width: int, height: int, fps: int) -> None:
        self.path = path
        self.size = (width, height, fps)
        self.closed = 0

    def write(self, frame: Any) -> None:
        return None

    def close(self) -> None:
        self.closed += 1


def _worker(tmp: Path, settings: Settings, *, detector: Any = None) -> tuple[Database, CameraWorker]:
    db = Database(str(tmp / "t.db"))
    cam = Camera(space_id="s1", name="客厅", pull_url="synthetic://")
    rule = EventRule(id="r1", name="测试")
    w = CameraWorker(
        cam, [rule], settings, db, detector if detector is not None else StubDetector(),
        StubVlm([]),
    )
    return db, w


def test_builtin_structure_kinds_and_protocols() -> None:
    for kind, name in (("stream", "video"), ("tracker", "yolo"), ("clip_encoder", "ffmpeg")):
        assert registry.DEFAULT_IMPL[kind] == name
        assert name in registry.available(kind)
        info = registry.preflight(kind, "")
        assert info["compatible"] is True and info["contract"] == "1.5"
    assert set(COMPONENT_KINDS) == set(registry.DEFAULT_IMPL)
    assert len(COMPONENT_KINDS) == 10
    # 协议为 runtime_checkable：鸭子类型对象直接满足
    assert isinstance(FakeStream(None, None), StreamSource)
    assert isinstance(FakeTracker(None, None), Tracker)
    assert isinstance(FakeEncoder("/tmp/x.mp4", 64, 64, 5), ClipEncoder)


def test_stream_plugin_injected_into_worker(use_impl: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[FakeStream] = []

    def build(settings: Any, camera: Any) -> FakeStream:
        s = FakeStream(settings, camera)
        created.append(s)
        return s

    use_impl("stream", "__fake_stream__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-stream-ok-"))
    s = _settings(tmp)
    db, w = _worker(tmp, s)
    try:
        assert type(w._stream.inner).__name__ == "FakeStream"
        assert created and created[0].camera.name == "客厅" and created[0].settings is s
        # 第三方流至少要能出 health（/api/status 会同步这些字段）
        assert w._stream_health()["reconnects"] == 0
    finally:
        w.stop()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_stream_plugin_incompatible_contract_falls_back(use_impl: Any) -> None:
    calls: list[int] = []

    def build(settings: Any, camera: Any) -> FakeStream:
        calls.append(1)
        return FakeStream(settings, camera)

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_impl("stream", "__stream_bad__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-stream-bad-"))
    s = _settings(tmp)
    db, w = _worker(tmp, s)
    try:
        assert calls == [], "契约不兼容时工厂体不得执行"
        assert type(w._stream.inner).__name__ == "VideoStream", "应退回内置 video 流源"
    finally:
        w.stop()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_stream_plugin_constructor_error_falls_back(use_impl: Any) -> None:
    def build(settings: Any, camera: Any) -> FakeStream:
        raise RuntimeError("推流地址解析失败")

    use_impl("stream", "__stream_boom__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-stream-boom-"))
    s = _settings(tmp)
    db, w = _worker(tmp, s)
    try:
        assert type(w._stream.inner).__name__ == "VideoStream"
    finally:
        w.stop()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_tracker_plugin_takes_precedence(use_impl: Any) -> None:
    built: list[FakeTracker] = []

    def build(settings: Any, camera: Any) -> FakeTracker:
        t = FakeTracker(settings, camera)
        built.append(t)
        return t

    use_impl("tracker", "__fake_tracker__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-tracker-ok-"))
    detector = StubDetector()  # 自带 track()，显式 tracker 实现应优先
    s = _settings(tmp, track_enabled=True)
    db, w = _worker(tmp, s, detector=detector)
    try:
        assert w.track_enabled is True
        assert w._track_detector.inner is built[0]
        hits = w._track_detector.track(None)
        assert hits[0].track_id == 7
    finally:
        w.stop()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_tracker_plugin_incompatible_falls_back_to_detector(use_impl: Any) -> None:
    calls: list[int] = []

    def build(settings: Any, camera: Any) -> FakeTracker:
        calls.append(1)
        return FakeTracker(settings, camera)

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_impl("tracker", "__tracker_bad__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-tracker-bad-"))
    detector = StubDetector()
    s = _settings(tmp, track_enabled=True)
    db, w = _worker(tmp, s, detector=detector)
    try:
        assert calls == []
        assert w._track_detector is detector, "退回 detector 自带的 track()"
    finally:
        w.stop()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_clip_encoder_plugin_assembled(use_impl: Any) -> None:
    def build(settings: Any, path: Any, width: int, height: int, fps: int) -> FakeEncoder:
        return FakeEncoder(path, width, height, fps)

    use_impl("clip_encoder", "__fake_encoder__", build)
    monkeypatch_tmp = Path(tempfile.mkdtemp(prefix="camwatch-enc-ok-"))
    s = _settings(monkeypatch_tmp)
    state = build_state(s)
    try:
        assert "clip_encoder" not in state.component_errors, state.component_errors
        comp = state.component_status()
        assert comp["impls"]["clip_encoder"] == "__fake_encoder__"
        assert comp["contracts"]["clip_encoder"] == "1.5"
        rec = state.recorder
        assert rec is not None and rec._uses_default_encoder is False
        enc = rec._encoder_factory(monkeypatch_tmp / "clip.mp4", 64, 48, 8)
        assert isinstance(enc.inner, FakeEncoder) and enc.size == (64, 48, 8)
        assert enc.path.name == "clip.mp4"
    finally:
        state.shutdown()
        shutil.rmtree(monkeypatch_tmp, ignore_errors=True)


def test_clip_encoder_incompatible_recorded_and_falls_back(use_impl: Any) -> None:
    calls: list[int] = []

    def build(settings: Any, path: Any, width: int, height: int, fps: int) -> FakeEncoder:
        calls.append(1)
        return FakeEncoder(path, width, height, fps)

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_impl("clip_encoder", "__encoder_bad__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-enc-bad-"))
    state = build_state(_settings(tmp))
    try:
        comp = state.component_status()
        assert comp["impls"]["clip_encoder"] == "ffmpeg"
        assert comp["contracts"]["clip_encoder"] == "1.5"
        assert "clip_encoder" in state.component_errors
        assert "主版本不兼容" in state.component_errors["clip_encoder"]
        assert state.recorder is not None and state.recorder._uses_default_encoder is True
        assert calls == []
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_health_and_status_cover_nine_kinds() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-nine-kinds-"))
    state = build_state(_settings(tmp))
    try:
        comp = state.component_status()
        assert list(comp["impls"]) and set(comp["impls"]) == set(COMPONENT_KINDS)
        assert set(comp["contracts"]) == set(COMPONENT_KINDS)
        assert comp["impls"]["stream"] == "video" and comp["contracts"]["stream"] == "1.5"
        assert comp["impls"]["tracker"] == "yolo" and comp["contracts"]["tracker"] == "1.5"
        assert comp["impls"]["clip_encoder"] == "ffmpeg"
        assert comp["contract_version"] == "1.5"
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_check_covers_structure_kinds(use_impl: Any) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-cli-struct-"))
    s_ok = _settings(tmp, detector_impl="yolo")
    lines: list[str] = []
    try:
        assert _check_plugins(s_ok, stub=False, lines=lines) is True
        text = "\n".join(lines)
        for kind, impl in (("stream", "video"), ("tracker", "yolo"), ("clip_encoder", "ffmpeg")):
            assert f"[可用] {kind}={impl} (契约 1.5)" in text, text

        def bad(settings: Any, camera: Any) -> Any:
            return None

        bad.camwatch_contract = "2.0"  # type: ignore[attr-defined]
        use_impl("stream", "__cli_stream_bad__", bad)
        s_bad = _settings(tmp, detector_impl="yolo")
        lines_bad: list[str] = []
        assert _check_plugins(s_bad, stub=False, lines=lines_bad) is False
        assert "[不兼容] stream=__cli_stream_bad__ (契约 2.0)" in "\n".join(lines_bad)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_stream_health_params_use_optional_public_protocol() -> None:
    """_tune_stream 只调用可选 configure_health；不向第三方流 setattr 注入内部字段。"""
    import tempfile

    class LegacyStream(FakeStream):
        pass

    class TunedStream(FakeStream):
        def __init__(self, settings: Any, camera: Any) -> None:
            super().__init__(settings, camera)
            self.config: StreamHealthConfig | None = None

        def configure_health(self, config: StreamHealthConfig) -> None:
            self.config = config

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-stream-tune-"))
    db = Database(str(tmp / "t.db"))
    settings = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
        prefetch_enabled=False, stream_max_age_s=123.0, stream_frozen_timeout_s=45.0,
        stream_max_consecutive_failures=4, stream_failure_burst=7,
        stream_failure_window_s=33.0,
    )
    cam = Camera(space_id="s1", name="cam", stream_max_age_s=77.0)
    rule = EventRule(id="r1", name="t")

    legacy = LegacyStream(settings, cam)
    CameraWorker(
        cam, [rule], settings, db, StubDetector(), StubVlm([]),
        stream_factory=lambda: legacy,
    )
    for attr in (
        "max_age_s", "max_consecutive_failures", "failure_burst",
        "failure_window_s", "frozen_timeout_s",
    ):
        assert not hasattr(legacy, attr), f"宿主不得 setattr 注入 {attr}"
    assert not isinstance(legacy, ConfigurableStreamSource)

    tuned = TunedStream(settings, cam)
    assert isinstance(tuned, ConfigurableStreamSource)
    CameraWorker(
        cam, [rule], settings, db, StubDetector(), StubVlm([]),
        stream_factory=lambda: tuned,
    )
    cfg = tuned.config
    assert isinstance(cfg, StreamHealthConfig)
    assert cfg.max_age_s == 77.0, "摄像头级寿命优先于全局"
    assert cfg.max_consecutive_failures == 4
    assert cfg.failure_burst == 7
    assert cfg.failure_window_s == 33.0
    assert cfg.frozen_timeout_s == 45.0
