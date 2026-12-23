"""事件证据选帧与事件备注/删除回归自测。

运行：cd app && python tests/test_evidence_incidents.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2
import numpy as np
from fastapi.testclient import TestClient

from camwatch.api.deps import build_state, set_state
from camwatch.api.main import create_app
from camwatch.config import Settings
from camwatch.models import Camera, EventRule, Incident
from camwatch.pipeline.ring import FrameItem
from camwatch.pipeline.sampler import CameraWorker, RuleRuntime
from camwatch.vision.pose import FallAssessment

passed: list[str] = []


class FrameScorePose:
    """用帧首像素值模拟姿态分，精确控制选帧结果。"""

    def estimate_all(self, frame, boxes=None):
        value = int(frame[0, 0, 0])
        score = value / 255.0
        return [FallAssessment(score=score, is_fall=value >= 100)]


def make_worker(tmp: Path, *, pose=FrameScorePose(), use_pose=True):
    worker = CameraWorker.__new__(CameraWorker)
    worker.settings = Settings(evidence_dir=str(tmp / "ev"))
    worker.camera = Camera(name="test", space_id="space")
    worker.pose = pose
    worker._update_status = lambda **kwargs: None
    rt = RuleRuntime(EventRule(name="摔倒", use_pose=use_pose, pose_fall_threshold=0.6))
    rt.trigger_ts = 10.0
    rt.window = [
        FrameItem(9.0, np.full((20, 30, 3), 255, np.uint8), source="prefetch"),
        FrameItem(10.0, np.full((40, 60, 3), 0, np.uint8)),
        FrameItem(11.0, np.full((40, 60, 3), 120, np.uint8)),
        FrameItem(12.0, np.full((40, 60, 3), 180, np.uint8)),
        FrameItem(13.0, np.full((40, 60, 3), 220, np.uint8)),
    ]
    return worker, rt


def test_evidence_selection():
    with tempfile.TemporaryDirectory(prefix="camwatch-evidence-") as raw:
        worker, rt = make_worker(Path(raw))
        path, meta = worker._save_evidence(rt, "fall")
        assert path and Path(path).exists(), "证据图应保存"
        image = cv2.imread(path)
        assert image.shape[:2] == (40, 60), "应选主环全尺寸帧，而不是预取小图"
        assert int(image[0, 0, 0]) == 220, "应选已倒地且姿态分最高的后段帧"
        assert meta["strategy"] == "fall_pose_best"
        assert meta["source"] == "main"
        assert meta["after_trigger_s"] == 3.0
        assert meta["pose_score"] == 0.863

        # 没有确认倒地帧时退回主环末帧，不取窗口中间帧。
        _, rt = make_worker(Path(raw), pose=FrameScorePose(), use_pose=True)
        for item in rt.window[1:]:
            item.frame[:] = 0
        path, meta = worker._save_evidence(rt, "fall")
        assert int(cv2.imread(path)[0, 0, 0]) == 0
        assert meta["strategy"] == "fall_main_last_no_pose"
        assert meta["frame_ts"] == 13.0

        # 普通规则维持中间帧语义，但同样优先主环全尺寸帧。
        _, rt = make_worker(Path(raw), use_pose=False)
        path, meta = worker._save_evidence(rt, "other")
        assert int(cv2.imread(path)[0, 0, 0]) == 180
        assert meta["strategy"] == "main_window_middle"
    passed.append("摔倒证据选帧：主环全尺寸 + 已倒地最高分 + 回退策略")


def test_incident_note_and_delete_api():
    with tempfile.TemporaryDirectory(prefix="camwatch-note-") as raw:
        tmp = Path(raw)
        settings = Settings(db_path=str(tmp / "api.db"), evidence_dir=str(tmp / "ev"), auto_start=False)
        state = build_state(settings)
        set_state(state)
        app = create_app(settings)
        client = TestClient(app)
        try:
            image_path = tmp / "ev" / "test.jpg"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            assert cv2.imwrite(str(image_path), np.zeros((10, 10, 3), np.uint8))
            incident = Incident(
                camera_id="cam", space_id="space", rule_id="fall", incident_type="fall",
                severity="high", title="摔倒", frame_path=str(image_path),
            )
            state.db.add_incident(incident)

            r = client.patch(f"/api/incidents/{incident.id}/note", json={"note": "  已通知家人处理  "})
            assert r.status_code == 200, r.text
            assert r.json()["note"] == "已通知家人处理"
            assert r.json()["detail"] == incident.detail
            assert client.get("/api/incidents").json()[0]["note"] == "已通知家人处理"
            assert client.get(f"/api/incidents/{incident.id}/frame").status_code == 200
            assert client.patch("/api/incidents/missing/note", json={"note": "x"}).status_code == 404

            assert client.delete(f"/api/incidents/{incident.id}").status_code == 200
            assert client.get("/api/incidents").json() == []
            assert not image_path.exists(), "删除事件应同步清理证据图"
            assert client.delete(f"/api/incidents/{incident.id}").status_code == 404
        finally:
            state.shutdown()
    passed.append("事件备注 PATCH、删除事件与证据图、404 回归")


def test_incident_batch_delete_and_clear_api():
    with tempfile.TemporaryDirectory(prefix="camwatch-batch-") as raw:
        tmp = Path(raw)
        settings = Settings(
            db_path=str(tmp / "api.db"), evidence_dir=str(tmp / "ev"),
            clips_dir=str(tmp / "clips"), auto_start=False,
        )
        state = build_state(settings)
        set_state(state)
        app = create_app(settings)
        client = TestClient(app)
        try:
            img_dir = tmp / "ev"
            img_dir.mkdir(parents=True, exist_ok=True)
            imgs = []
            incidents = []
            for n in range(4):
                p = img_dir / f"e{n}.jpg"
                assert cv2.imwrite(str(p), np.full((8, 8, 3), n * 40, np.uint8))
                imgs.append(p)
                inc = Incident(
                    camera_id="cam", space_id="space", rule_id="fall", incident_type="fall",
                    severity="high", title=f"摔倒{n}", frame_path=str(p),
                )
                state.db.add_incident(inc)
                incidents.append(inc)

            # 片段：一批挂在事件上，外加孤儿片段与未绑定的临时 capture_*.mp4。
            clips_root = tmp / "clips"
            for n in range(4):
                cdir = clips_root / "cam"
                cdir.mkdir(parents=True, exist_ok=True)
                clip = cdir / f"{incidents[n].id}.mp4"
                clip.write_bytes(b"clip")
                state.db.update_incident_clip(incidents[n].id, f"cam/{incidents[n].id}.mp4")
            orphan_dir = clips_root / "cam_orphan"
            orphan_dir.mkdir(parents=True, exist_ok=True)
            orphan_clip = orphan_dir / "orphan.mp4"
            orphan_clip.write_bytes(b"orphan")
            tmp_clip = clips_root / "cam_capture" / "capture_deadbeef.mp4"
            tmp_clip.parent.mkdir(parents=True, exist_ok=True)
            tmp_clip.write_bytes(b"capturing")

            assert len(client.get("/api/incidents").json()) == 4

            # 批量删除：混合存在的 id 与不存在的 id，不存在的应被忽略。
            r = client.post(
                "/api/incidents/batch-delete",
                json={"ids": [incidents[0].id, "missing-id", incidents[2].id, incidents[0].id]},
            )
            assert r.status_code == 200, r.text
            assert r.json()["deleted"] == 2, "去重+忽略不存在后应删除 2 条"
            remaining = {x["id"] for x in client.get("/api/incidents").json()}
            assert remaining == {incidents[1].id, incidents[3].id}
            assert not imgs[0].exists() and not imgs[2].exists(), "批量删除应清理对应证据图"
            assert imgs[1].exists() and imgs[3].exists(), "未删除事件的证据图应保留"

            # 空列表：不报错、不误删。
            r = client.post("/api/incidents/batch-delete", json={"ids": []})
            assert r.status_code == 200 and r.json()["deleted"] == 0
            assert len(client.get("/api/incidents").json()) == 2

            # 清空：删除全部剩余事件并清理证据图。
            r = client.delete("/api/incidents")
            assert r.status_code == 200, r.text
            assert r.json()["deleted"] == 2
            assert client.get("/api/incidents").json() == []
            assert all(not p.exists() for p in imgs), "清空应清理所有证据图"
            assert list(clips_root.rglob("*.mp4")) == [], "清空应删除 clips_dir 下全部回放片段"
            assert not orphan_clip.exists() and not tmp_clip.exists()
            assert not (clips_root / "cam").exists(), "清空的空子目录应一并移除"

            # 清空后再清空：幂等，返回 0。
            assert client.delete("/api/incidents").json()["deleted"] == 0
        finally:
            state.shutdown()
    passed.append("事件批量删除（去重/忽略无效 id/证据图清理）与清空（含幂等）")


def main():
    test_evidence_selection()
    test_incident_note_and_delete_api()
    test_incident_batch_delete_and_clear_api()
    print("PASS:", " / ".join(passed))


if __name__ == "__main__":
    main()
