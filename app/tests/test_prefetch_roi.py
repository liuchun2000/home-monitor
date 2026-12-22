"""P1-3 预取小图 + P1-4 ROI 裁剪自测。

运行：
    cd app && python tests/test_prefetch_roi.py
依赖：pydantic / numpy（opencv、ultralytics、insightface 都不需要）

覆盖点：
  1. ROI 纯函数：外扩框、裁剪、放大、坐标映射回原帧（关键：评分用原帧尺寸）
  2. 放大 ROI 上检测出的小目标关键点，映射回原帧后 hip_rel 仍按原帧高度算
  3. 人框已占满画面时不做 ROI（避免无收益放大）
  4. 预取线程在巡检期持续攒小图：idle 5s 也不至于触发时只有一帧
  5. 触发窗口 = 触发前预取小图 + 触发后全尺寸帧，证据里带来源统计
  6. prefetch_enabled=0 时退回 P1-2（从主 ring 取触发前帧）
"""

from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import wait_until                              # noqa: E402

import numpy as np  # noqa: E402

from camwatch.config import Settings                        # noqa: E402
from camwatch.db import Database                            # noqa: E402
from camwatch.models import Camera, CameraRule, EventRule, Space, TriggerMode  # noqa: E402
from camwatch.pipeline.sampler import CameraWorker           # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream     # noqa: E402
from camwatch.vision import roi as R                         # noqa: E402
from camwatch.vision.detector import Detection, StubDetector  # noqa: E402
from camwatch.vision.vlm import StubVlm                      # noqa: E402

passed: list[str] = []


def make_env(prefetch=True, fps=30):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-p13-"))
    s = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        prefetch_enabled=prefetch,
        prefetch_fps=8.0, prefetch_width=160,
    )
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space, tmp


# --------------------------------------------------------------------------- 1. ROI 纯函数
def test_roi_helpers():
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    box = (100.0, 100.0, 160.0, 220.0)   # 60×120，占画面比例很小

    assert R.area_ratio(box, frame.shape) < 0.05
    expanded = R.expand_box(box, frame.shape, pad=1.2)
    assert expanded[0] < box[0] and expanded[2] > box[2], "外扩应比原框大"
    assert expanded[1] < box[1] and expanded[3] > box[3]

    sub, offset = R.crop(frame, expanded)
    assert offset == (int(expanded[0]), int(expanded[1]))
    assert sub.shape[0] < frame.shape[0] and sub.shape[1] < frame.shape[1]

    prep = R.prepare_roi(frame, [box], pad=1.2, min_gain_ratio=0.5, min_side=256, max_scale=4.0)
    assert prep is not None, "小目标应触发 ROI 裁剪"
    roi_img, off, scale, info = prep
    assert scale > 1.0 and info["applied"]
    assert roi_img.shape[1] > sub.shape[1], "ROI 应被放大"
    passed.append("ROI 纯函数（外扩/裁剪/放大）")


# --------------------------------------------------------------------------- 2. 坐标映射回原帧
def test_roi_coordinate_mapping():
    """放大 ROI 里检测到的人框/关键点，映射回原帧后 hip_rel 用原帧高度算。"""
    frame_shape = (360, 640, 3)
    box = (100.0, 100.0, 160.0, 220.0)   # box_h=120 → scale≈2.13
    prep = R.prepare_roi(np.zeros(frame_shape, dtype=np.uint8), [box], min_side=256, max_scale=4.0)
    assert prep is not None
    _, offset, scale, _ = prep

    # 假设在放大 ROI 里检测到人框正好是整张 ROI，关键点髋部在 ROI 高度的 0.85 处
    roi_box = (0.0, 0.0, 256.0, 256.0)
    kpts = [[0.0, 0.0, 0.0]] * 17
    kpts[11] = [128.0, 218.0, 0.9]
    kpts[12] = [128.0, 218.0, 0.9]

    mapped_box = R.map_box_scaled(roi_box, offset, scale)
    mapped_kpts = R.map_points_scaled(kpts, offset, scale)
    assert mapped_box[0] >= offset[0] - 1 and mapped_box[2] <= 640 + 1, "映射后不应超出原帧太多"
    # hip_y 映射回去应约等于 offset_y + (218 / scale)，落在原帧范围
    hip_y = mapped_kpts[11][1]
    assert 0 < hip_y < frame_shape[0], f"髋部映射后应在原帧内，实际 {hip_y}"

    # 用映射后的关键点/框评分：aspect 与角度不受缩放影响，hip_rel 用原帧高度
    from camwatch.vision.pose import assess_pose
    assess = assess_pose(mapped_kpts, mapped_box, frame_shape, threshold=0.6)
    assert 0 <= assess.score <= 1
    assert 0 <= assess.hip_rel <= 1, "hip_rel 必须是相对原帧高度的 0~1 值"
    passed.append("ROI 坐标映射回原帧（hip_rel 语义不变）")


# --------------------------------------------------------------------------- 3. 大目标跳过 ROI
def test_roi_skipped_for_large_box():
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    big = (20.0, 20.0, 620.0, 340.0)   # 占画面 ~87%
    assert R.select_roi([big], frame.shape, min_gain_ratio=0.5)[0] is None
    assert R.prepare_roi(frame, [big], min_gain_ratio=0.5) is None
    passed.append("大目标跳过 ROI（避免无收益放大）")


# --------------------------------------------------------------------------- 4/5. 预取攒帧 + 窗口
def test_prefetch_window():
    """巡检期预取线程在后台攒小图；触发时窗口应含触发前预取帧。

    时序解耦（修 flaky）：
      - 触发由测试线程观察「共享帧源实时计数」后置位 ready 事件驱动，
        不再要求识别线程在一段墙钟时间内恰好看到预取达标；
      - 断言证据里的 window_prefetch_frames（真正的被测语义），而不是
        CameraStatus 镜像字段（由工作线程周期性同步，慢机器上可能滞后）；
      - worker 启停用 try/finally，失败不泄漏线程。
    """
    s, db, space, tmp = make_env(prefetch=True)
    PREFETCH_READY = 6
    ready = threading.Event()

    class _ReadyThenPersonDetector:
        """预取帧攒够前不命中，ready 置位后每帧都命中 person。"""

        def __init__(self) -> None:
            self.calls = 0

        def detect(self, frame: Any) -> list[Detection]:
            self.calls += 1
            if not ready.is_set():
                return []
            return [Detection("person", 0.9)]

    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"],
        idle_interval_s=0.15, active_interval_s=0.05, pre_buffer_s=0.4,
        window_s=0.2, vlm_max_frames=6, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id="fall")])
    w = CameraWorker(
        cam, [rule], s, db, _ReadyThenPersonDetector(),
        StubVlm([{"is_event": True, "confidence": 0.9, "reason": "ok"}]),
        stream_factory=lambda: SyntheticStream(fps=40),
    )
    w.start()
    try:
        # 直接读共享帧源 health（实时值），不依赖 worker 状态镜像的同步节拍
        ready_ok = wait_until(
            lambda: (w._frame_source.health().get("prefetch_frames", 0) or 0) >= PREFETCH_READY,
            timeout=10.0,
        )
        prefetch_live = int(w._frame_source.health().get("prefetch_frames", 0) or 0)
        assert ready_ok, f"预取线程 10s 内未攒够 {PREFETCH_READY} 帧，实际 {prefetch_live}"
        ready.set()
        got_inc = wait_until(lambda: db.count_incidents() >= 1, timeout=10.0)
        assert got_inc, f"应产生事件，实际状态 {w.get_status().model_dump()}"
        inc = db.list_incidents()[0]
        assert inc.evidence.get("window_prefetch_frames", 0) >= 1, (
            f"触发窗口应含触发前预取帧，实际证据 {inc.evidence}"
        )
        assert prefetch_live >= PREFETCH_READY
    finally:
        w.stop()
        db.close()
    passed.append("预取攒帧 + 触发窗口含触发前小图")


# --------------------------------------------------------------------------- 6. 关闭预取退回 P1-2
def test_prefetch_disabled_fallback():
    s, db, space, tmp = make_env(prefetch=False)
    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"],
        idle_interval_s=0.05, active_interval_s=0.05, pre_buffer_s=0.05,
        window_s=0.15, vlm_max_frames=3, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id="fall")])
    w = CameraWorker(
        cam, [rule], s, db, StubDetector([[], ["person"]]),
        StubVlm([{"is_event": True, "confidence": 0.9, "reason": "ok"}]),
        stream_factory=lambda: SyntheticStream(fps=30),
    )
    assert w.prefetch_enabled is False, "关闭预取时 worker 不应启动预取"
    assert w._frame_source.prefetch_enabled is False
    w.start()
    try:
        got_inc = wait_until(lambda: w.get_status().incidents >= 1, timeout=8.0)
        st = w.get_status()
        assert got_inc, "关闭预取后 P0/P1-2 链路仍应正常触发"
        assert st.prefetch_frames == 0, "关闭预取不该有小图帧"
        inc = db.list_incidents()[0]
        assert inc.evidence.get("window_prefetch_frames", 0) == 0
    finally:
        w.stop()
        db.close()
    passed.append("关闭预取退回 P1-2 行为")


if __name__ == "__main__":
    test_roi_helpers()
    test_roi_coordinate_mapping()
    test_roi_skipped_for_large_box()
    test_prefetch_window()
    test_prefetch_disabled_fallback()
    print("PASS:", " / ".join(passed))
