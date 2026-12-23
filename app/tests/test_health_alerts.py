"""第 3 波自测：E 健康告警接口 + G HLS 预览配置/静态资源。

运行：
    cd app && .venv/bin/python tests/test_health_alerts.py

覆盖：
  - HealthMonitor 持续阈值（pending→alert）、严重度升级、恢复记录、stopped 不告警；
  - 四类条件：摄像头离线 / 画面卡死 / VLM 不可达 / 片段存储水位；
  - HTTP：/api/health 携带 preview/storage，/api/health/alerts 返回结构；
  - G：mediamtx.yml 开启 hls，/vendor/hls.min.js 可访问，vendor 文件存在。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("CAMWATCH_STUB", "1")

from camwatch.config import Settings  # noqa: E402
from camwatch.health import HealthMonitor  # noqa: E402
from camwatch.models import CameraStatus, PipelineState  # noqa: E402


def make_settings(tmp: Path, **kw: object) -> Settings:
    data: dict[str, object] = dict(
        db_path=str(tmp / "h.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        clips_enabled=False,
        auto_start=False,
        health_sustain_s=60.0,
        stream_frozen_timeout_s=90.0,
        health_disk_warn_ratio=0.8,
        health_disk_critical_ratio=0.95,
    )
    data.update(kw)
    return Settings(**data)  # type: ignore[arg-type]


def test_offline_and_frozen_sustained() -> None:
    settings = make_settings(Path(tempfile.mkdtemp(prefix="camwatch-health-")))
    monitor = HealthMonitor(settings)
    row = CameraStatus(
        camera_id="cam1", camera_name="大门", state=PipelineState.ERROR,
        last_error="stream error", stream_reconnects=4,
    )
    health = {"vlm_reachable": True, "vlm_error": ""}

    r0 = monitor.evaluate([row], health, None, now=1000.0)
    assert r0["alerts"] == [] and len(r0["pending"]) == 1, r0
    assert r0["pending"][0]["kind"] == "camera_offline"
    assert r0["pending"][0]["held_s"] == 0.0
    # 持续未达阈值 → 仍 pending，不告警
    r1 = monitor.evaluate([row], health, None, now=1030.0)
    assert r1["alerts"] == [] and len(r1["pending"]) == 1
    assert r1["pending"][0]["held_s"] == 30.0
    # 持续满 60s → 进入 alerts
    r2 = monitor.evaluate([row], health, None, now=1061.0)
    assert len(r2["alerts"]) == 1, r2
    a = r2["alerts"][0]
    assert a["kind"] == "camera_offline" and a["severity"] == "critical"
    assert a["camera_id"] == "cam1" and "大门" in a["message"]
    assert a["since"] and a["held_s"] >= 60.0

    # 换成画面卡死（连接正常但 120s 无新帧）
    frozen = CameraStatus(
        camera_id="cam2", camera_name="走廊", state=PipelineState.IDLE,
        last_frame_age_s=120.0, decoded_fps=0.0,
    )
    r3 = monitor.evaluate([frozen], health, None, now=1061.0)
    assert len(r3["pending"]) == 1 and r3["pending"][0]["kind"] == "stream_frozen"
    r4 = monitor.evaluate([frozen], health, None, now=1125.0)
    assert any(x["kind"] == "stream_frozen" and x["severity"] == "critical" for x in r4["alerts"]), r4

    # 已停止摄像头不报离线/卡死
    stopped = CameraStatus(
        camera_id="cam3", state=PipelineState.STOPPED, last_frame_age_s=999.0,
    )
    r5 = monitor.evaluate([stopped], health, None, now=1130.0)
    assert not any(x.get("camera_id") == "cam3" for x in r5["alerts"] + r5["pending"]), r5
    print("PASS: 离线/卡死持续阈值与 stopped 过滤")


def test_vlm_disk_and_recovery() -> None:
    settings = make_settings(Path(tempfile.mkdtemp(prefix="camwatch-health2-")))
    monitor = HealthMonitor(settings)
    health_down = {"vlm_reachable": False, "vlm_error": "connect timeout", "vlm_queue": {}}
    storage_warn = {"clips_bytes": 850, "limit_bytes": 1000, "ratio": 0.85, "clip_files": 3}

    r0 = monitor.evaluate([], health_down, storage_warn, now=2000.0)
    pending = {x["kind"]: x for x in r0["pending"]}
    assert set(pending) == {"vlm_unavailable", "disk_watermark"}, r0

    r1 = monitor.evaluate([], health_down, storage_warn, now=2061.0)
    by_kind = {x["kind"]: x for x in r1["alerts"]}
    assert by_kind["vlm_unavailable"]["severity"] == "warning", by_kind
    assert by_kind["disk_watermark"]["severity"] == "warning", by_kind

    # VLM 持续 120s（2×sustain）升级 critical；磁盘水位 96% 升级 critical
    storage_crit = {"clips_bytes": 960, "limit_bytes": 1000, "ratio": 0.96, "clip_files": 4}
    r2 = monitor.evaluate([], health_down, storage_crit, now=2181.0)
    by_kind = {x["kind"]: x for x in r2["alerts"]}
    assert by_kind["vlm_unavailable"]["severity"] == "critical", by_kind
    assert by_kind["disk_watermark"]["severity"] == "critical", by_kind

    # 条件消失 → alerts 清空，记录 recovered
    r3 = monitor.evaluate([], {"vlm_reachable": True}, {"clips_bytes": 10, "limit_bytes": 1000, "ratio": 0.01}, now=2200.0)
    assert r3["alerts"] == [] and r3["pending"] == [], r3
    recovered_kinds = {x["kind"] for x in r3["recovered"]}
    assert {"vlm_unavailable", "disk_watermark"} <= recovered_kinds, r3["recovered"]
    print("PASS: VLM 升级/磁盘水位分级/恢复记录")


def test_http_health_preview_vendor() -> None:
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-health-http-"))
    settings = make_settings(tmp, preview_mode="auto", hls_base_url="")
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        h = client.get("/api/health")
        assert h.status_code == 200, h.text
        body = h.json()
        assert body["preview"] == {"mode": "auto", "hls_base_url": ""}, body.get("preview")
        assert body["storage"]["limit_bytes"] == settings.clips_max_bytes
        assert "recording" in body and "enabled" in body["recording"]

        al = client.get("/api/health/alerts")
        assert al.status_code == 200, al.text
        payload = al.json()
        for key in ("alerts", "pending", "recovered", "sustain_s", "checked_at"):
            assert key in payload, payload
        assert isinstance(payload["alerts"], list) and isinstance(payload["pending"], list)

        # G：mediamtx 开启 HLS，hls.js 本地 vendor 可访问
        root = Path(__file__).resolve().parents[1]
        mtx = (root / "mediamtx.yml").read_text(encoding="utf-8")
        assert "hls: yes" in mtx, "mediamtx.yml 应开启 hls: yes"
        assert "hlsAddress: :8888" in mtx
        vendor = root / "camwatch" / "web" / "vendor" / "hls.min.js"
        assert vendor.is_file() and vendor.stat().st_size > 10000
        v = client.get("/vendor/hls.min.js")
        assert v.status_code == 200, v.status_code
        assert "javascript" in v.headers.get("content-type", "")
        assert len(v.content) > 10000
        print("PASS: HTTP /api/health 预览配置 + /api/health/alerts + hls 资源")
    finally:
        state.shutdown()
        set_state(None)


def main() -> None:
    test_offline_and_frozen_sustained()
    test_vlm_disk_and_recovery()
    test_http_health_preview_vendor()
    print("ALL PASS: E 健康告警接口 + G HLS 配置/资源")


if __name__ == "__main__":
    main()
