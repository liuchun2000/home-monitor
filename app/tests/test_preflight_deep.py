"""阶段 B：宽松签名校验与 --check --deep 深预检。"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

from camwatch import registry
from camwatch.cli import _check_plugins, _deep_preflight_args, main
from camwatch.config import Settings
from camwatch.plugins import COMPONENT_KINDS


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


class _GoodDetector:
    def detect(self, frame: Any) -> list[Any]:
        return []


class _VarArgsDetector:
    def detect(self, *args: Any, **kwargs: Any) -> list[Any]:
        return []


def test_check_shape_signature_lenient() -> None:
    """宽松签名校验：按宿主调用形式 bind，允许 *args/**kwargs 与默认值。"""

    class NoArgDetector:
        def detect(self) -> list[Any]:
            return []

    class ExtraDefaultDetector:
        def detect(self, frame: Any, extra: int = 0) -> list[Any]:
            return []

    ok, reason = registry.check_shape("detector", NoArgDetector())
    assert ok is False and "签名不兼容" in reason and "detect()" in reason
    assert registry.check_shape("detector", _GoodDetector())[0] is True
    assert registry.check_shape("detector", _VarArgsDetector())[0] is True
    assert registry.check_shape("detector", ExtraDefaultDetector())[0] is True
    # 显式关闭签名检查时只看成员
    assert registry.check_shape("detector", NoArgDetector(), check_signatures=False)[0] is True


def test_check_shape_signature_required_keywords() -> None:
    """宿主必传的关键字参数缺失时判为签名不兼容。"""

    class NoKwStream:
        def read(self) -> Any:
            return None

        def health(self) -> dict[str, Any]:
            return {}

        def close(self) -> None:
            pass

    class KwStream(NoKwStream):
        def read(self, *, latest: bool = True) -> Any:
            return None

    assert registry.check_shape("stream", NoKwStream())[0] is False
    assert registry.check_shape("stream", KwStream())[0] is True


class _BadShapeDetector:
    def __init__(self, closed: list[int]) -> None:
        self._closed = closed

    def close(self) -> None:
        self._closed.append(1)


def test_deep_preflight_constructs_and_closes() -> None:
    """deep=True 构造实例并跑形状校验，随后释放资源；默认不构造。"""
    calls: list[int] = []
    closed: list[int] = []

    def build_bad(settings: Any) -> Any:
        calls.append(1)
        return _BadShapeDetector(closed)

    registry.register("detector", "__deep_bad__", build_bad)
    try:
        shallow = registry.preflight("detector", "__deep_bad__")
        assert shallow["compatible"] is True and calls == [] and closed == []
        assert shallow["deep"] is False

        deep = registry.preflight("detector", "__deep_bad__", deep=True, args=(Settings(),))
        assert deep["compatible"] is False
        assert "契约结构不兼容" in deep["reason"]
        assert calls == [1] and closed == [1]
    finally:
        registry._BUILTIN["detector"].pop("__deep_bad__", None)


def test_deep_preflight_bad_signature_rejected() -> None:
    class BadSignatureDetector:
        def detect(self) -> list[Any]:
            return []

    def build(settings: Any) -> Any:
        return BadSignatureDetector()

    registry.register("detector", "__deep_sig__", build)
    try:
        info = registry.preflight("detector", "__deep_sig__", deep=True, args=(Settings(),))
        assert info["compatible"] is False and "签名不兼容" in info["reason"]
    finally:
        registry._BUILTIN["detector"].pop("__deep_sig__", None)


def test_deep_preflight_constructor_error_reported() -> None:
    def build(settings: Any) -> Any:
        raise RuntimeError("boom")

    registry.register("detector", "__deep_boom__", build)
    try:
        info = registry.preflight("detector", "__deep_boom__", deep=True, args=(Settings(),))
        assert info["compatible"] is False and "构造失败: boom" in info["reason"]
    finally:
        registry._BUILTIN["detector"].pop("__deep_boom__", None)


def test_deep_preflight_args_shape() -> None:
    """stream/tracker 传 (settings, camera)，clip_encoder 传五参。"""
    from camwatch.models import Camera

    s = Settings()
    stream_args = _deep_preflight_args("stream", s)
    assert len(stream_args) == 2 and isinstance(stream_args[1], Camera)
    assert _deep_preflight_args("tracker", s)[1].id
    enc_args = _deep_preflight_args("clip_encoder", s)
    assert len(enc_args) == 5 and enc_args[2:] == (64, 64, 1)
    assert _deep_preflight_args("detector", s) == (s,)


class _AnyComponent:
    """对任意契约方法都返回可调用对象的占位组件，用于在不加载重依赖时走通深预检。"""

    def __getattr__(self, name: str) -> Any:
        return lambda *a, **kw: None


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_cli_check_plugins_deep_ok_and_bad(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-deep-cli-"))
    added: list[str] = []
    try:
        for kind in COMPONENT_KINDS:
            registry.register(kind, "__deep_ok__", lambda *a, _k=kind, **kw: _AnyComponent())
            added.append(kind)
        s = _settings(tmp, **{f"{k}_impl": "__deep_ok__" for k in COMPONENT_KINDS})
        lines: list[str] = []
        assert _check_plugins(s, stub=False, lines=lines, deep=True) is True
        assert "（深预检）" in lines[0]
        assert sum("[可用]" in line for line in lines) == len(COMPONENT_KINDS)

        registry.register("detector", "__deep_bad2__", lambda *a, **kw: object())
        s_bad = _settings(tmp, **{
            **{f"{k}_impl": "__deep_ok__" for k in COMPONENT_KINDS},
            "detector_impl": "__deep_bad2__",
        })
        lines_bad: list[str] = []
        assert _check_plugins(s_bad, stub=False, lines=lines_bad, deep=True) is False
        text = "\n".join(lines_bad)
        assert "[不兼容] detector=__deep_bad2__" in text
        assert "契约结构不兼容" in text
    finally:
        for kind in added:
            registry._BUILTIN.get(kind, {}).pop("__deep_ok__", None)
        registry._BUILTIN.get("detector", {}).pop("__deep_bad2__", None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_deep_requires_check() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--deep"])
    assert exc.value.code == 2


def test_cli_check_stub_skips_visual_in_deep_mode() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-deep-stub-"))
    try:
        s = _settings(tmp, detector_impl="__never__", vlm_impl="__never__",
                      pose_impl="__never__", face_impl="__never__")
        lines: list[str] = []
        # stub 模式跳过视觉四类，不会解析 __never__，也不会构造其余默认实现之外的组件
        assert _check_plugins(s, stub=True, lines=lines, deep=False) is True
        assert "detector" not in "\n".join(lines)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
