"""无模型/无摄像头端到端自测：CAMWATCH_STUB 之外的纯逻辑驱动。

运行：
    cd app && python tests/test_pipeline.py
依赖：pydantic / numpy（opencv、ultralytics、VLM 都不需要，全部用 stub 注入）
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                      # noqa: E402
from camwatch.db import Database                         # noqa: E402
from camwatch.models import (                            # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, Space, TriggerMode,
)
from camwatch.pipeline.sampler import CameraWorker       # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import StubDetector        # noqa: E402
from camwatch.vision.vlm import StubVlm                  # noqa: E402

passed: list[str] = []


def make_db():
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-test-"))
    db_path = str(tmp / "test.db")
    settings = Settings(db_path=db_path, evidence_dir=str(tmp / "evidence"))
    db = Database(db_path)
    space = Space(name="测试空间")
    db.save_space(space)
    return tmp, settings, db, space


def test_sampling_period_switch():
    """验证命中关联物后，下一次取帧时刻从 idle 周期切到 active 周期。"""
    _, settings, db, space = make_db()
    rule = EventRule(
        id="t", name="测试", trigger_classes=["person"], idle_interval_s=5.0,
        active_interval_s=0.25, window_s=2.0, save_evidence=False,
    )
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id="t")])
    w = CameraWorker(
        cam, [rule], settings, db, StubDetector([]), StubVlm([]),
        stream_factory=lambda: SyntheticStream(fps=60),
    )
    rt = w.runtimes["t"]

    rt.state = PipelineState.IDLE
    rt.last_eval_ts = 100.0
    due_idle = w._next_due(100.0)

    rt.state = PipelineState.TRIGGERED
    rt.last_active_ts = 100.0
    due_active = w._next_due(100.0)

    assert abs(due_idle - 105.0) < 1e-6, f"巡检周期应为 5s，实际 {due_idle}"
    assert abs(due_active - 100.25) < 1e-6, f"触发周期应为 0.25s，实际 {due_active}"
    w.stop()
    db.close()
    passed.append("采样周期动态切换 (5s -> 0.25s)")


def test_object_pipeline():
    """验证 object 模式全链路：巡检 → YOLO 命中 → 加密采样 → VLM → 落库。"""
    _, settings, db, space = make_db()
    rule = EventRule(
        id="fall", name="摔倒", trigger_mode=TriggerMode.OBJECT,
        trigger_classes=["person"], object_min_confidence=0.4,
        idle_interval_s=0.05, active_interval_s=0.01, pre_buffer_s=0.02,
        window_s=0.1, vlm_max_frames=4, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    cam = Camera(name="bedroom", space_id=space.id, rules=[CameraRule(rule_id="fall")])
    # 前两次巡检无命中，第三次检出 person
    detector = StubDetector([[], [], ["person"]])
    vlm = StubVlm([{"is_event": True, "confidence": 0.93, "reason": "自测命中"}])
    w = CameraWorker(
        cam, [rule], settings, db, detector, vlm,
        stream_factory=lambda: SyntheticStream(fps=60),
    )
    w.start()
    deadline = time.time() + 8
    st = w.get_status()
    while time.time() < deadline:
        st = w.get_status()
        if st.incidents >= 1:
            break
        time.sleep(0.02)
    w.stop()

    assert st.incidents >= 1, f"应产生至少 1 条事件，实际状态: {st.model_dump()}"
    assert st.yolo_hits >= 1, "应有 YOLO 关联物命中"
    assert st.vlm_calls >= 1, "应触发 VLM 调用"
    assert detector.calls >= 3, "应完成至少 3 次巡检检测"
    incidents = db.list_incidents()
    assert any(i.incident_type == "fall" for i in incidents), "应落库 fall 事件"
    assert any(i.rule_id == "fall" for i in incidents), "事件应关联规则 fall"
    db.close()
    passed.append("object 模式端到端 (巡检→命中→加密→VLM→落库)")


def test_schedule_flip():
    """验证 schedule 模式：VLM 结果翻转时才产生事件（含恢复事件），不重复告警。"""
    _, settings, db, space = make_db()
    rule = EventRule(
        id="window", name="窗户", trigger_mode=TriggerMode.SCHEDULE,
        idle_interval_s=0.05, window_s=0.0, vlm_max_frames=1,
        cooldown_s=0.0, confidence_threshold=0.5, save_evidence=False,
    )
    cam = Camera(name="living", space_id=space.id, rules=[CameraRule(rule_id="window")])
    vlm = StubVlm([
        {"is_event": True, "confidence": 0.9, "reason": "窗扇打开"},
        {"is_event": False, "confidence": 0.9, "reason": "窗扇关闭"},
    ])
    w = CameraWorker(
        cam, [rule], settings, db, StubDetector([]), vlm,
        stream_factory=lambda: SyntheticStream(fps=60),
    )
    w.start()
    deadline = time.time() + 8
    while time.time() < deadline:
        if w.get_status().incidents >= 2:
            break
        time.sleep(0.02)
    w.stop()

    types = [i.incident_type for i in db.list_incidents() if i.rule_id == "window"]
    assert "window" in types, f"应产生 window 事件，实际: {types}"
    assert "window_recovered" in types, f"应产生恢复事件，实际: {types}"
    # 第三次判定仍是 False（stub 重复最后项），不应再增事件
    assert len(types) == 2, f"状态未变化不应重复告警，实际: {types}"
    db.close()
    passed.append("schedule 模式状态翻转 (开→关，不重复告警)")


def test_supervisor_sync():
    """验证按数据库配置创建 worker、参数变化触发重启。"""
    _, settings, db, space = make_db()
    from camwatch.pipeline.supervisor import Supervisor

    sup = Supervisor(
        settings, db, StubDetector([]), StubVlm([]),
        stream_factory=lambda: SyntheticStream(fps=60),
    )
    rule = EventRule(id="r", name="规则", trigger_classes=["person"], idle_interval_s=5)
    db.save_rule(rule)
    cam = Camera(name="c", space_id=space.id, rules=[CameraRule(rule_id="r")])
    db.save_camera(cam)

    sup.sync(autostart=False)
    assert cam.id in sup.workers, "应为启用的摄像头创建 worker"
    assert sup.workers[cam.id].runtimes["r"].rule.idle_interval_s == 5.0

    # 覆盖率覆盖参数生效
    cam2 = Camera(
        **{**cam.model_dump(), "rules": [CameraRule(rule_id="r", overrides={"idle_interval_s": 0.5})]}
    )
    db.save_camera(cam2)
    sup.sync(autostart=False)
    assert sup.workers[cam.id].runtimes["r"].rule.idle_interval_s == 0.5, "摄像头级参数覆盖未生效"

    sup.stop_all()
    db.close()
    passed.append("Supervisor 配置同步与参数覆盖")


if __name__ == "__main__":
    test_sampling_period_switch()
    test_object_pipeline()
    test_schedule_flip()
    test_supervisor_sync()
    print("PASS:", " / ".join(passed))