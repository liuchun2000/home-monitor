"""C1 分级触发 + C2 候选先行的回归自测。

运行：
    cd app && .venv/bin/python tests/test_c1_c2.py

全部用 stub / 临时目录 / 假流，不需要真实摄像头、模型或 Ollama。
  C1-1 帧差信号：基准帧不误触发、静止不触发、变化触发、超时失效
  C1-2 motion 模式：运动期走高频 active 节拍，静止退回 idle 兜底
  C1-3 姿态累计期强制维持高频（避免确认被切回低频）
  C2-1 门控通过即发候选事件（pending），VLM 命中升级 confirmed、不重复落库
  C2-2 VLM 未命中标记 false_positive，不新建事件；计数正确
  C2-3 默认 candidate_first=false 时行为不变（VLM 命中才落库一条）
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                        # noqa: E402
from camwatch.db import Database                            # noqa: E402
from camwatch.models import (                               # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, ReviewStatus, Space, TriggerMode,
)
from camwatch.pipeline.sampler import CameraWorker           # noqa: E402
from camwatch.streaming.shared import SharedFrameSource      # noqa: E402
from camwatch.vision.detector import Detection, StubDetector  # noqa: E402
from camwatch.vision.vlm import StubVlm, VlmVerdict           # noqa: E402

passed: list[str] = []


class FakeStream:
    is_opened = False
    health: dict = {}

    def close(self):
        pass

    def open(self):
        return True

    def read(self, latest=False):
        return None


def make_env(**kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-c1c2-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"), **kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space


def make_worker(rule, db, space, s, *, detector=None, vlm=None, pose=None):
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    return CameraWorker(
        cam, [rule], s, db,
        detector or StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
        stream_factory=lambda: FakeStream(), pose=pose,
    )


# --------------------------------------------------------------------------- C1-1
def test_c1_motion_signal():
    src = SharedFrameSource(
        FakeStream(), motion_enabled=True, motion_fps=4.0,
        motion_threshold=0.02, motion_hold_s=2.0,
    )
    now = 100.0
    base = np.zeros((48, 64, 3), dtype=np.uint8)
    src._detect_motion(base, now)
    assert not src.motion_active(now + 0.1), "基准帧不应触发运动"
    src._detect_motion(base.copy(), now + 0.3)
    assert not src.motion_active(now + 0.4), "静止帧不应触发运动"
    changed = base.copy()
    changed[:, :32] = 255
    src._detect_motion(changed, now + 0.6)
    assert src.motion_active(now + 0.7), "变化帧应触发运动"
    assert not src.motion_active(now + 0.6 + 2.5), "超过保持窗口应失效"
    passed.append("C1-1 帧差信号（基准/静止/变化/超时）")


# --------------------------------------------------------------------------- C1-2
def test_c1_dynamic_eval_interval():
    s, db, space = make_env(motion_enabled=True)
    rule = EventRule(
        id="fall", name="摔倒", trigger_mode=TriggerMode.MOTION,
        trigger_classes=["person"], use_pose=False,
        idle_interval_s=5.0, active_interval_s=0.25, window_s=4.0,
        motion_hold_s=8.0, motion_threshold=0.02, save_evidence=False,
    )
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    now = 1000.0

    # 无运动：兜底巡检节拍
    assert not w._frame_source.motion_active(now)
    assert abs(w._eval_interval(rt, now) - 5.0) < 1e-9
    # 有运动：高频节拍
    w._frame_source._detect_motion(
        np.zeros((48, 64, 3), dtype=np.uint8), now
    )
    changed = np.zeros((48, 64, 3), dtype=np.uint8)
    changed[:, :32] = 255
    w._frame_source._detect_motion(changed, now + 0.3)  # > 1/motion_fps(0.25)，越过节流
    assert w._frame_source.motion_active(now + 0.4)
    assert abs(w._eval_interval(rt, now + 0.4) - 0.25) < 1e-9, "运动期应走高频"

    # 姿态累计期：即使无运动也强制高频
    w._frame_source._motion_last_ts = 0.0
    rule2 = rule.model_copy(update={"use_pose": True})
    rt.rule = rule2
    rt.pose_since = now
    assert abs(w._eval_interval(rt, now + 20) - 0.25) < 1e-9, "姿态累计期应维持高频"
    w.stop()
    db.close()
    passed.append("C1-2 动态评估节拍（运动高频/静止兜底/姿态累计维持）")


# --------------------------------------------------------------------------- C2-1
def test_c2_candidate_then_confirmed():
    s, db, space = make_env()
    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=False,
        idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05,
        pre_buffer_s=0.0, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False, candidate_first=True,
    )
    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "确认摔倒"}])
    w = make_worker(rule, db, space, s, vlm=vlm)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    # 门控通过（YOLO 命中 person）→ 立即发候选
    w._step_rule(rt, t0, frame, _person_det(), t0)
    assert rt.state == PipelineState.TRIGGERED
    assert rt.candidate_incident_id, "候选先行应产生候选事件 id"
    assert w.get_status().candidates_sent == 1
    before = db.list_incidents()
    assert len(before) == 1 and before[0].evidence.get("review_status") == ReviewStatus.PENDING.value

    # VLM 命中复核 → 升级 confirmed，不新建事件
    w._finish_vlm(rt, VlmVerdict(True, 0.9, "确认摔倒", {}))
    assert rt.candidate_incident_id == ""
    assert w.get_status().reviews_done == 1
    after = db.list_incidents()
    assert len(after) == 1, "复核不应重复落库"
    assert after[0].evidence.get("review_status") == ReviewStatus.CONFIRMED.value
    assert after[0].evidence.get("reviewed") is True
    w.stop()
    db.close()
    passed.append("C2-1 候选先行→VLM 命中升级 confirmed、不重复落库")


# --------------------------------------------------------------------------- C2-2
def test_c2_candidate_false_positive():
    s, db, space = make_env()
    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=False,
        idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05,
        pre_buffer_s=0.0, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False, candidate_first=True,
    )
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    assert rt.candidate_incident_id
    # VLM 未命中 → 标记 false_positive，不新建事件
    w._finish_vlm(rt, VlmVerdict(False, 0.2, "只是躺在沙发", {}))
    assert w.get_status().reviews_done == 1
    assert w.get_status().false_positives == 1
    items = db.list_incidents()
    assert len(items) == 1, "误报复核不应新建事件"
    assert items[0].evidence.get("review_status") == ReviewStatus.FALSE_POSITIVE.value
    w.stop()
    db.close()
    passed.append("C2-2 VLM 未命中标记 false_positive、不重复落库")


# --------------------------------------------------------------------------- C2-3
def test_c2_default_behavior_unchanged():
    s, db, space = make_env()
    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=False,
        idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05,
        pre_buffer_s=0.0, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False,  # candidate_first 默认 false
    )
    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "命中"}])
    w = make_worker(rule, db, space, s, vlm=vlm)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    assert not rt.candidate_incident_id, "默认不应发候选"
    assert w.get_status().candidates_sent == 0
    assert db.list_incidents() == [], "默认应等 VLM 命中才落库"
    # VLM 命中 → 正常落库一条
    w._finish_vlm(rt, VlmVerdict(True, 0.9, "命中", {}))
    items = db.list_incidents()
    assert len(items) == 1
    assert "review_status" not in items[0].evidence
    w.stop()
    db.close()
    passed.append("C2-3 默认关闭候选时行为不变（VLM 命中才落库一条）")


def _person_det():
    return [Detection(class_name="person", confidence=0.9, bbox=(0, 0, 16, 16))]


if __name__ == "__main__":
    test_c1_motion_signal()
    test_c1_dynamic_eval_interval()
    test_c2_candidate_then_confirmed()
    test_c2_candidate_false_positive()
    test_c2_default_behavior_unchanged()
    print("PASS:", " / ".join(passed))
