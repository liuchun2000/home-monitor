"""官方示例插件包真装验收：须先 pip install ./examples/camwatch-plugin-demo。

本地未安装时整文件 skip；CI 在真实 pip install 后执行，覆盖
entry_points 发现 → 契约协商 → 装配 → 管道/通知调用 → close() → /api/health。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("camwatch_plugin_demo")

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

import camwatch_plugin_demo  # noqa: E402
from camwatch import registry  # noqa: E402
from camwatch.api.deps import build_state, set_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402
from camwatch.models import Camera, EventRule, Incident  # noqa: E402
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.plugins import FaceGateContext, FaceGateDecision  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import Detection  # noqa: E402
from camwatch.vision.vlm import StubVlm  # noqa: E402


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _clean_impl_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    for kind in registry.DEFAULT_IMPL:
        monkeypatch.delenv(f"CAMWATCH_{kind.upper()}_IMPL", raising=False)


def test_demo_entry_points_discovered_and_contract_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for kind in ("detector", "notifier", "face_gate"):
        assert "demo" in registry.available(kind)
        info = registry.preflight(kind, "demo")
        assert info["compatible"] is True, info
        assert info["contract"] == camwatch_plugin_demo.CONTRACT == "1.1"
        assert info["name"] == "demo"


def test_demo_assembled_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_impl_env(monkeypatch)
    for kind in ("detector", "notifier", "face_gate"):
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", "demo")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-assemble-"))
    state = build_state(_settings(tmp))
    try:
        assert not state.component_errors, state.component_errors
        assert type(state.detector.inner).__name__ == "FrameDeltaDetector"
        assert type(state.notifier._inner.inner).__name__ == "JsonlNotifier"
        assert type(state.face_gate_policy.inner).__name__ == "PassThroughGate"
        comp = state.component_status()
        for kind in ("detector", "notifier", "face_gate"):
            assert comp["impls"][kind] == "demo"
            assert comp["contracts"][kind] == "1.1"
        detector, notifier, gate = state.detector, state.notifier._inner, state.face_gate_policy
    finally:
        state.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    # 三个示例组件的 close() 均应在 shutdown 时被调用一次
    assert detector.closed == 1
    assert notifier.closed == 1
    assert gate.closed == 1


def test_demo_in_pipeline() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-pipe-"))
    db = Database(str(tmp / "t.db"))
    s = _settings(tmp)
    cam = Camera(space_id="s1", name="客厅", pull_url="synthetic://")
    rule = EventRule(id="r1", name="测试")
    try:
        w = CameraWorker(
            cam, [rule], s, db,
            camwatch_plugin_demo.build_detector(s), StubVlm([]),
            stream_factory=lambda: SyntheticStream(fps=60),
            face_gate_policy=camwatch_plugin_demo.build_face_gate(s),
        )
        try:
            stream = SyntheticStream(fps=60)
            f1, f2 = stream.read(), stream.read()
            stream.close()
            assert isinstance(w.detector, camwatch_plugin_demo.FrameDeltaDetector)
            hits = w.detector.detect(f1)
            assert isinstance(hits, list)
            hits2 = w.detector.detect(f2)
            assert all(isinstance(h, Detection) for h in hits2)
            ctx = FaceGateContext(
                camera_name="客厅", fa=None, hits=hits2, rule=rule, settings=s,
                band=0.3, ceiling=0.5, arbitration=False,
            )
            decision = w.face_gate_policy.decide(ctx)
            assert isinstance(decision, FaceGateDecision)
            assert decision.passed is True and decision.decision == "known"
        finally:
            w.stop()
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_demo_jsonl_notifier() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-notify-"))
    out = tmp / "events.jsonl"
    n = camwatch_plugin_demo.JsonlNotifier(out_path=str(out))
    try:
        incident = Incident(
            camera_id="c1", rule_id="r1", incident_type="fall",
            severity="critical", title="示例事件",
        )
        assert n.publish(incident) is True
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 1
        assert rows[0]["id"] == incident.id and rows[0]["title"] == "示例事件"
        n.close()
        assert n.closed == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_demo_event_subscriber_in_bus_and_health(monkeypatch: pytest.MonkeyPatch) -> None:
    """示例插件 camwatch.events 订阅（incident.demo）：装配可观测 + 事件总线派发写 JSONL。"""
    from fastapi.testclient import TestClient

    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-events-"))
    out = tmp / "events.jsonl"
    monkeypatch.setenv("CAMWATCH_PLUGIN_DEMO_EVENTS_OUT", str(out))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        subs = {x["label"]: x for x in state.event_subscribers}
        assert "incident.demo" in subs, (
            "示例插件缺少 camwatch.events 入口 incident.demo（本机安装的是旧版元数据），"
            "请重新执行 pip install --no-deps ./examples/camwatch-plugin-demo"
        )
        assert subs["incident.demo"]["contract"] == "1.1"
        assert subs["incident.demo"]["priority"] == 0
        assert "incident.demo" not in state.event_subscriber_errors
        incident = Incident(
            camera_id="c1", rule_id="r1", incident_type="fall",
            severity="critical", title="事件订阅示例",
        )
        state.event_bus.emit_incident(incident)
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        assert rows and rows[-1]["id"] == incident.id
        plugins = TestClient(create_app(s)).get("/api/health").json()["plugins"]
        assert any(x["label"] == "incident.demo" for x in plugins["event_subscribers"])
        assert plugins["event_errors"] == {}
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_demo_health_exposes_impls_and_contracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    _clean_impl_env(monkeypatch)
    for kind in ("detector", "notifier", "face_gate"):
        monkeypatch.setenv(f"CAMWATCH_{kind.upper()}_IMPL", "demo")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-health-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        client = TestClient(create_app(s))
        resp = client.get("/api/health")
        assert resp.status_code == 200, resp.text
        comp = resp.json()["components"]
        assert comp["contract_version"] == "1.5"
        for kind in ("detector", "notifier", "face_gate"):
            assert comp["impls"][kind] == "demo"
            assert comp["contracts"][kind] == "1.1"
            assert "demo" in comp["available"][kind]
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
