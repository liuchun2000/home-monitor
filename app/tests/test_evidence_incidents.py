"""事件证据选帧与事件备注/删除回归自测。

运行：cd app && python tests/test_evidence_incidents.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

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


def main():
    test_evidence_selection()
    test_incident_note_and_delete_api()
    print("PASS:", " / ".join(passed))


if __name__ == "__main__":
    main()
