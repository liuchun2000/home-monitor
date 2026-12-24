"""REST 路由 CRUD 与边界分支验收（rules / spaces / cameras / system）。

覆盖 rules / spaces / cameras / system / health 的 CRUD 与边界分支：
  - rules：创建、更新（含 404）、删除（含 404）及删除后漏报报告归属清空；
  - spaces：创建、更新（含 404）、删除（含被摄像头绑定 400 与 404）；
  - cameras：创建/更新校验（space_id、overrides、notify_policy 400）、mediamtx 自动解析、
    probe、snapshot（404/503/JPEG）、start/stop、reset-cooldown、删除级联目录清理；
  - system：dashboard 校验与幽灵 id 清理、status 的 VLM 队列告警与通知策略运行态、defaults/schema/pipeline sync；
  - health：preview_mode 非法回落 auto、health/alerts 懒建 HealthMonitor。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.models import Camera, CameraStatus, MissReport, PipelineState, Space  # noqa: E402


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "routes.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        clips_enabled=False,
        face_enabled=False,
        pose_enabled=False,
        mqtt_enabled=False,
        auto_start=False,
        stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.fixture()
def ctx(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-routes-"))
    settings = _settings(tmp)
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        yield client, state, settings, tmp
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- rules
def test_rules_crud_and_delete_clears_miss_report_owner(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    initial = client.get("/api/rules").json()
    assert initial, "初始化应带预置规则"

    created = client.post("/api/rules", json={"name": "定制规则"}).json()
    rule_id = created["id"]
    assert rule_id in [r["id"] for r in client.get("/api/rules").json()]

    updated = client.put(f"/api/rules/{rule_id}", json={"confidence_threshold": 0.75})
    assert updated.status_code == 200, updated.text
    assert updated.json()["confidence_threshold"] == 0.75
    assert client.put("/api/rules/no-such", json={"name": "x"}).status_code == 404

    report = state.db.add_miss_report(
        MissReport(
            camera_id="cam-x", rule_id=rule_id,
            start_ts="2026-12-24T00:00:00+08:00", end_ts="2026-12-24T01:00:00+08:00",
        )
    )
    assert report.rule_id == rule_id

    deleted = client.delete(f"/api/rules/{rule_id}")
    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert client.delete(f"/api/rules/{rule_id}").status_code == 404
    # 规则删除后漏报报告仍保留，但不再归属已删规则（storage/sqlite/rules.py delete_rule 分支）
    rows = state.db.list_miss_reports()
    assert [r.id for r in rows] == [report.id]
    assert rows[0].rule_id == ""


# --------------------------------------------------------------------------- spaces
def test_spaces_crud_and_delete_guards(ctx: Any) -> None:
    client, _state, _settings_, _tmp = ctx
    space = client.post("/api/spaces", json={"name": "客厅", "description": "一楼"}).json()
    sid = space["id"]

    r = client.put(f"/api/spaces/{sid}", json={"description": "二楼改"})
    assert r.status_code == 200 and r.json()["description"] == "二楼改"
    assert client.put("/api/spaces/no-such", json={"name": "x"}).status_code == 404
    assert client.delete("/api/spaces/no-such").status_code == 404

    cam = client.post("/api/cameras", json={"space_id": sid, "name": "客厅门口"})
    assert cam.status_code == 200, cam.text
    conflict = client.delete(f"/api/spaces/{sid}")
    assert conflict.status_code == 400 and "摄像头" in conflict.json()["detail"]

    client.delete(f"/api/cameras/{cam.json()['id']}")
    empty = client.post("/api/spaces", json={"name": "空空间"}).json()
    ok = client.delete(f"/api/spaces/{empty['id']}")
    assert ok.status_code == 200 and ok.json() == {"ok": True}


# --------------------------------------------------------------------------- cameras
def test_cameras_crud_validation_and_mediamtx_resolve(ctx: Any) -> None:
    client, _state, settings, _tmp = ctx
    space = client.post("/api/spaces", json={"name": "院子"}).json()
    sid = space["id"]

    # 创建：space_id 不存在 / overrides 非法均 400
    assert client.post("/api/cameras", json={"space_id": "no-such", "name": "x"}).status_code == 400
    bad_rules = {"space_id": sid, "name": "x", "rules": [{"rule_id": "fall", "overrides": {"nope": 1}}]}
    assert client.post("/api/cameras", json=bad_rules).status_code == 400

    created = client.post(
        "/api/cameras",
        json={
            "space_id": sid, "name": "大门", "source_type": "mediamtx",
            "ingest_path": "front", "rules": [{"rule_id": "fall", "enabled": True}],
        },
    )
    assert created.status_code == 200, created.text
    cam = created.json()
    cid = cam["id"]
    assert cam["pull_url"].startswith(settings.media_rtsp_base.rstrip("/"))
    assert cam["pull_url"].endswith("/front")

    # 更新：404 / notify_policy 非法 400 / space_id 不存在 400 / mediamtx 清空 pull_url 后重新解析
    assert client.put("/api/cameras/no-such", json={"name": "x"}).status_code == 404
    bad_policy = client.put(f"/api/cameras/{cid}", json={"notify_policy": {"dedup_scope": "bad"}})
    assert bad_policy.status_code == 400 and "通知策略非法" in bad_policy.json()["detail"]
    assert client.put(f"/api/cameras/{cid}", json={"space_id": "no-such"}).status_code == 400

    updated = client.put(
        f"/api/cameras/{cid}",
        json={
            "name": "大门-改", "pull_url": "", "ingest_path": "front2",
            "notify_policy": {"enabled": True, "dedup_window_s": 30.0},
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["name"] == "大门-改"
    assert body["pull_url"].endswith("/front2")
    assert body["notify_policy"]["dedup_window_s"] == 30.0

    # probe：stub 模式给出合成信息；不存在 404
    probe = client.post(f"/api/cameras/{cid}/probe")
    assert probe.status_code == 200
    assert probe.json()["ok"] is True and probe.json()["width"] == 640
    assert client.post("/api/cameras/no-such/probe").status_code == 404


def test_camera_snapshot_start_stop_and_cooldowns(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, _settings_, tmp = ctx
    space = client.post("/api/spaces", json={"name": "s"}).json()
    cid = client.post(
        "/api/cameras",
        json={"space_id": space["id"], "name": "cam", "rules": [{"rule_id": "fall", "enabled": True}]},
    ).json()["id"]

    # snapshot：不存在 404；未运行无帧 503；有帧返回 JPEG
    assert client.get("/api/cameras/no-such/snapshot").status_code == 404
    assert client.get(f"/api/cameras/{cid}/snapshot").status_code == 503
    import numpy as np

    monkeypatch.setattr(state.supervisor, "latest_frame", lambda _cid: np.zeros((8, 8, 3), dtype=np.uint8))
    shot = client.get(f"/api/cameras/{cid}/snapshot")
    assert shot.status_code == 200
    assert shot.headers["content-type"] == "image/jpeg"
    assert shot.content.startswith(b"\xff\xd8")
    assert "no-store" in shot.headers.get("cache-control", "")

    # start：失败 400；成功但读不到状态 500；成功并返回状态
    assert client.post("/api/cameras/no-such/start").status_code == 400
    monkeypatch.setattr(state.supervisor, "start_camera", lambda _cid: True)
    monkeypatch.setattr(state.supervisor, "get_status", lambda _cid: None)
    assert client.post(f"/api/cameras/{cid}/start").status_code == 500
    monkeypatch.setattr(
        state.supervisor, "get_status",
        lambda _cid: CameraStatus(camera_id=cid, camera_name="cam", state=PipelineState.IDLE),
    )
    started = client.post(f"/api/cameras/{cid}/start")
    assert started.status_code == 200 and started.json()["ok"] is True
    assert started.json()["status"]["camera_id"] == cid

    # stop：透传 supervisor 结果
    monkeypatch.setattr(state.supervisor, "stop_camera", lambda _cid: True)
    assert client.post(f"/api/cameras/{cid}/stop").json() == {"ok": True}

    # 冷却重置：摄像头级 404 / 成功；规则级 404 / 未绑定 400 / 成功
    assert client.post("/api/cameras/no-such/reset-cooldown").status_code == 404
    monkeypatch.setattr(
        state.supervisor, "reset_camera_cooldowns", lambda _cid: {"cleared": 2}
    )
    reset_cam = client.post(f"/api/cameras/{cid}/reset-cooldown")
    assert reset_cam.status_code == 200 and reset_cam.json() == {"ok": True, "cleared": 2}
    assert client.post("/api/cameras/no-such/rules/fall/reset-cooldown").status_code == 404
    assert client.post(f"/api/cameras/{cid}/rules/not-bound/reset-cooldown").status_code == 400
    monkeypatch.setattr(state.supervisor, "reset_cooldown", lambda _cid, _rid: {"cleared": 1})
    reset_rule = client.post(f"/api/cameras/{cid}/rules/fall/reset-cooldown")
    assert reset_rule.status_code == 200 and reset_rule.json() == {"ok": True, "cleared": 1}

    # delete：404；成功时级联清理 clips/evidence 下该摄像头目录
    assert client.delete("/api/cameras/no-such").status_code == 404
    for base in (Path(tmp / "clips") / cid, Path(tmp / "ev") / cid):
        base.mkdir(parents=True, exist_ok=True)
        (base / "residue.jpg").write_text("x", encoding="utf-8")
    deleted = client.delete(f"/api/cameras/{cid}")
    assert deleted.status_code == 200 and deleted.json() == {"ok": True}
    assert not (Path(tmp / "clips") / cid).exists()
    assert not (Path(tmp / "ev") / cid).exists()
    assert client.get("/api/cameras").json() == []


# --------------------------------------------------------------------------- system
def test_dashboard_validation_and_ghost_filtering(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    space = Space(name="s")
    state.db.save_space(space)
    cams = [Camera(space_id=space.id, name=f"c{i}") for i in range(10)]
    for c in cams:
        state.db.save_camera(c)
    ids = [c.id for c in cams]

    assert client.get("/api/dashboard").json() == []
    assert client.put("/api/dashboard", json={"camera_ids": ["ghost"]}).status_code == 400
    assert client.put("/api/dashboard", json={"camera_ids": ids}).status_code == 400
    saved = client.put("/api/dashboard", json={"camera_ids": [ids[0], ids[1], ids[0]]})
    assert saved.status_code == 200 and saved.json() == [ids[0], ids[1]]
    assert client.get("/api/dashboard").json() == [ids[0], ids[1]]

    # 摄像头被删后，GET 顺手剔除失效条目并回写
    state.db.delete_camera(ids[0])
    assert client.get("/api/dashboard").json() == [ids[1]]
    assert state.db.list_dashboard() == [ids[1]]


def test_meta_defaults_schema_and_pipeline_sync(ctx: Any) -> None:
    client, _state, _settings_, _tmp = ctx
    defaults = client.get("/api/meta/defaults").json()
    assert "vlm_schema" in defaults and "vlm_prompt" in defaults
    assert isinstance(defaults["preset_rule_ids"], list) and defaults["preset_rule_ids"]
    schema = client.get("/api/schema/rules")
    assert schema.status_code == 200 and isinstance(schema.json(), dict)
    sync = client.post("/api/pipeline/sync")
    assert sync.status_code == 200 and sync.json()["ok"] is True and "workers" in sync.json()


def test_status_exposes_vlm_queue_and_notify_state(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, _settings_, _tmp = ctx

    class _FakeExec:
        def stats(self) -> dict[str, Any]:
            return {"backlog_alert": True, "backlog_reason": "积压 5 条"}

    class _FakePolicy:
        def describe(self, cam_id: str) -> dict[str, Any]:
            return {"enabled": True, "quiet_now": True, "camera": cam_id}

    monkeypatch.setattr(state, "vlm_executor", _FakeExec())
    monkeypatch.setattr(
        state.supervisor, "all_status",
        lambda: [CameraStatus(camera_id="cam-1", camera_name="一号", state=PipelineState.IDLE)],
    )
    monkeypatch.setattr(state, "policy_notifier", _FakePolicy())
    rows = client.get("/api/status").json()
    assert len(rows) == 1
    assert rows[0]["vlm_queue"]["backlog_alert"] is True
    assert rows[0]["queue_alert"] == "积压 5 条"
    assert rows[0]["notify"] == {"enabled": True, "quiet_now": True, "camera": "cam-1"}

    monkeypatch.setattr(state, "policy_notifier", None)
    monkeypatch.setattr(state, "vlm_executor", None)
    rows2 = client.get("/api/status").json()
    assert rows2[0]["notify"] is None and rows2[0]["vlm_queue"] is None
    assert rows2[0]["queue_alert"] == ""


def test_health_preview_fallback_and_alerts_lazy_monitor(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    state.settings.preview_mode = "not-a-mode"  # 非法值回落 auto
    state.health_monitor = None
    health = client.get("/api/health").json()
    assert health["preview"]["mode"] == "auto"
    alerts = client.get("/api/health/alerts")
    assert alerts.status_code == 200 and state.health_monitor is not None
    body = alerts.json()
    assert {"alerts", "pending", "recovered"} <= set(body)
