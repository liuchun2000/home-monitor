"""P0-2 契约版本协商验收：声明解析、兼容矩阵、装配拒绝与降级、health/CLI 可观测。

覆盖：
  1. check_contract 兼容矩阵（1.0/1.1/1.2/2.0/0.9/未声明/非法）；
  2. contract_of 支持工厂函数、组件类与实例属性；
  3. preflight 不构造实例即可报出契约与兼容性；
  4. 工厂声明 1.0 兼容装配，contracts 与 /api/health 记录真实声明值；
  5. 工厂声明 9.0 在构造前被拒绝（计数器为 0），走既有降级路径；
  6. 仅组件类声明：兼容记录 / 不兼容先 close() 再拒绝；
  7. 可选组件（pose/face）契约不兼容时置 None + 错误记录；
  8. 未声明插件在 1.x 期间按兼容处理并记 "undeclared"；
  9. cli --check 对不兼容实现输出 [不兼容] 并返回失败码。

运行：
    cd app && .venv/bin/python -m pytest tests/test_plugin_contract.py -q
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
from camwatch.plugins import CONTRACT_VERSION as PLUGIN_CONTRACT_VERSION
from camwatch.vision.detector import Detection, YoloDetector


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
def use_factory(monkeypatch: pytest.MonkeyPatch):
    """注册测试用组件工厂并在用例结束后清理注册表与环境变量。"""
    added: list[tuple[str, str]] = []

    def _use(kind: str, name: str, factory: Any, *, auto_contract: bool = True) -> str:
        if auto_contract:
            registry.register(kind, name, factory)
        else:
            # 绕过 register 的自动契约标注，模拟第三方未声明 camwatch_contract
            registry._BUILTIN.setdefault(kind.lower(), {})[name.lower()] = factory
        added.append((kind.lower(), name.lower()))
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", name)
        monkeypatch.delenv("CAMWATCH_STUB", raising=False)
        return name

    yield _use
    for kind, name in added:
        registry._BUILTIN.get(kind, {}).pop(name, None)


class PlainDetector:
    """最小可用检测器（无重依赖）。"""

    def detect(self, frame: Any) -> list[Detection]:
        return []


def test_check_contract_matrix() -> None:
    host = registry.CONTRACT_VERSION
    assert host == PLUGIN_CONTRACT_VERSION == "1.5"
    assert registry.check_contract("1.0")[0] is True
    assert registry.check_contract("1.1")[0] is True
    assert registry.check_contract("1.1.2")[0] is True
    assert registry.check_contract("1.2")[0] is True
    assert registry.check_contract("1.3")[0] is True
    assert registry.check_contract("1.4")[0] is True
    assert registry.check_contract("1.5")[0] is True
    ok, reason = registry.check_contract("1.6")
    assert ok is False and "升级 camwatch" in reason
    for declared in ("2.0", "0.9", "9.0"):
        ok, reason = registry.check_contract(declared)
        assert ok is False and "主版本不兼容" in reason, declared
    ok, reason = registry.check_contract(None)
    assert ok is True and "未声明" in reason
    ok, reason = registry.check_contract("not-a-version")
    assert ok is False and "非法" in reason


def test_contract_of_sources() -> None:
    def factory(settings: Any) -> Any:
        return None

    class Acme:
        camwatch_contract = "1.0"

    assert registry.contract_of(None) is None
    assert registry.contract_of(factory) is None
    assert registry.contract_of(Acme) == "1.0"
    assert registry.contract_of(Acme()) == "1.0"
    factory.camwatch_contract = "1.1"  # type: ignore[attr-defined]
    assert registry.contract_of(factory) == "1.1"
    factory.camwatch_contract = 123  # type: ignore[attr-defined]
    assert registry.contract_of(factory) is None


def test_preflight_does_not_construct(use_factory: Any) -> None:
    calls: list[int] = []

    def build(settings: Any) -> Any:
        calls.append(1)
        return PlainDetector()

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_factory("detector", "__preflight_bad__", build)
    info = registry.preflight("detector", "__preflight_bad__")
    assert calls == [], "preflight 不应构造组件实例"
    assert info["name"] == "__preflight_bad__"
    assert info["contract"] == "9.0" and info["compatible"] is False
    assert "主版本不兼容" in info["reason"]

    ok_info = registry.preflight("detector", "yolo")
    assert ok_info["compatible"] is True and ok_info["contract"] == "1.5"
    assert calls == []


def test_compatible_declared_factory_assembles(use_factory: Any) -> None:
    from fastapi.testclient import TestClient

    from camwatch.api.main import create_app

    closed: list[int] = []

    class AcmeDetector(PlainDetector):
        camwatch_contract = "1.0"

        def close(self) -> None:
            closed.append(1)

    def build(settings: Any) -> Any:
        return AcmeDetector()

    build.camwatch_contract = "1.0"  # type: ignore[attr-defined]
    use_factory("detector", "__contract_10__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-10-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        assert "detector" not in state.component_errors
        assert type(state.detector.inner).__name__ == "AcmeDetector"
        assert state.component_contracts["detector"] == "1.0"
        assert state.component_status()["contracts"]["detector"] == "1.0"
        assert state.component_status()["contract_version"] == "1.5"
        comp = TestClient(create_app(s)).get("/api/health").json()["components"]
        assert comp["impls"]["detector"] == "__contract_10__"
        assert comp["contracts"]["detector"] == "1.0"
        assert comp["capabilities"]["face_library"] is False
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
    assert closed == [1]


def test_incompatible_factory_rejected_before_construct(use_factory: Any) -> None:
    calls: list[int] = []

    def build(settings: Any) -> Any:
        calls.append(1)
        return PlainDetector()

    build.camwatch_contract = "9.0"  # type: ignore[attr-defined]
    use_factory("detector", "__contract_90__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-90-"))
    state = build_state(_settings(tmp))
    try:
        assert calls == [], "契约不兼容时工厂体不得执行"
        assert "detector" in state.component_errors
        assert "主版本不兼容" in state.component_errors["detector"]
        assert isinstance(state.detector.inner, YoloDetector), "关键组件退回内置默认"
        assert state.component_status()["impls"]["detector"] == "yolo"
        assert state.component_contracts["detector"] == "1.5"
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_class_declared_contract_and_close_on_reject(use_factory: Any) -> None:
    """仅组件类声明：兼容时记录声明值；不兼容时先 close() 再拒绝。"""
    calls: list[int] = []
    closed: list[int] = []

    class CompatibleDetector(PlainDetector):
        camwatch_contract = "1.0"

    class FutureDetector(PlainDetector):
        camwatch_contract = "2.0"

        def close(self) -> None:
            closed.append(1)

    def build_ok(settings: Any) -> Any:
        calls.append(1)
        return CompatibleDetector()

    def build_bad(settings: Any) -> Any:
        calls.append(1)
        return FutureDetector()

    # 工厂函数本身不标注，绕过 register 的自动标注以验证类属性声明
    use_factory("detector", "__class_ok__", build_ok, auto_contract=False)
    use_factory("detector", "__class_bad__", build_bad, auto_contract=False)

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-class-"))
    s = _settings(tmp, detector_impl="__class_ok__")
    state = build_state(s)
    try:
        assert type(state.detector.inner).__name__ == "CompatibleDetector"
        assert state.component_contracts["detector"] == "1.0"
    finally:
        state.shutdown()

    s_bad = _settings(tmp, detector_impl="__class_bad__")
    state_bad = build_state(s_bad)
    try:
        assert calls == [1, 1], "类声明不兼容时组件已构造，随后被拒绝"
        assert closed == [1], "拒绝前应调用可选 close() 释放资源"
        assert "detector" in state_bad.component_errors
        assert "主版本不兼容" in state_bad.component_errors["detector"]
        assert isinstance(state_bad.detector.inner, YoloDetector)
        assert state_bad.component_contracts["detector"] == "1.5"
    finally:
        state_bad.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_optional_components_incompatible_disable(use_factory: Any) -> None:
    def build_pose(settings: Any) -> Any:
        return object()

    def build_face(settings: Any) -> Any:
        return object()

    build_pose.camwatch_contract = "2.0"  # type: ignore[attr-defined]
    build_face.camwatch_contract = "1.9"  # type: ignore[attr-defined]
    use_factory("pose", "__bad_pose__", build_pose)
    use_factory("face", "__bad_face__", build_face)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-opt-"))
    state = build_state(_settings(tmp, pose_enabled=True, face_enabled=True))
    try:
        assert state.pose is None and state.face is None
        assert "pose" in state.component_errors and "face" in state.component_errors
        assert state.component_status()["impls"]["pose"] is None
        assert state.component_status()["impls"]["face"] is None
        assert state.component_contracts["pose"] is None
        assert state.component_contracts["face"] is None
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_undeclared_plugin_accepted_with_marker(use_factory: Any) -> None:
    def build(settings: Any) -> Any:
        return PlainDetector()

    use_factory("detector", "__undeclared__", build, auto_contract=False)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-undeclared-"))
    state = build_state(_settings(tmp))
    try:
        assert "detector" not in state.component_errors
        assert type(state.detector.inner).__name__ == "PlainDetector"
        assert state.component_status()["contracts"]["detector"] == "undeclared"
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_check_reports_incompatible_contract(use_factory: Any) -> None:
    def build(settings: Any) -> Any:
        return PlainDetector()

    build.camwatch_contract = "2.0"  # type: ignore[attr-defined]
    use_factory("detector", "__cli_bad__", build)
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-cli-"))
    s = _settings(tmp, detector_impl="__cli_bad__")
    try:
        lines: list[str] = []
        assert _check_plugins(s, stub=False, lines=lines) is False
        text = "\n".join(lines)
        assert f"插件契约: {registry.CONTRACT_VERSION}" in text
        assert "[不兼容] detector=__cli_bad__ (契约 2.0)" in text
        assert "主版本不兼容" in text
        assert "[可用] face_gate=three_band (契约 1.5)" in text

        # 兼容场景全部通过；stub 模式跳过视觉四类
        s_ok = _settings(tmp, detector_impl="yolo")
        lines_ok: list[str] = []
        assert _check_plugins(s_ok, stub=False, lines=lines_ok) is True
        lines_stub: list[str] = []
        assert _check_plugins(s, stub=True, lines=lines_stub) is True
        assert "detector" not in "\n".join(lines_stub)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    test_check_contract_matrix()
    test_contract_of_sources()
    print("ALL PASS: 契约协商纯函数（装配与 CLI 用例请用 pytest 运行）")


if __name__ == "__main__":
    main()
