"""P1 初筛自测：姿态（摔倒）与人脸（陌生人）。

运行：
    cd app && python tests/test_pose_face.py
依赖：pydantic / numpy（opencv、ultralytics、insightface 都不需要，全部用 stub 注入）

覆盖点：
  1. assess_pose 的几何判断：横躺关键点判倒地、直立关键点判未倒地
  2. 姿态门控：单帧倒地不算，必须持续 pose_confirm_s 才放行到 VLM
  3. 姿态门控：站立/坐下不放行，VLM 一次都不该被调用
  4. 人脸门控：命中家人库 → 不告警
  5. 人脸门控：确认陌生人 → 放行并落库，证据里带人脸依据
  6. 门控未注入（None）时退回 P0 行为，不因缺模型而卡死
  8. 家人库空 + face_empty_as_stranger=True（默认）→ 见到人即陌生人，放行落库
  9. 家人库空 + face_empty_as_stranger=False → 跳过，不告警
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import wait_until                               # noqa: E402

from camwatch.config import Settings                       # noqa: E402
from camwatch.db import Database                          # noqa: E402
from camwatch.models import Camera, CameraRule, EventRule, Space   # noqa: E402
from camwatch.pipeline.sampler import CameraWorker         # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream   # noqa: E402
from camwatch.vision.detector import StubDetector          # noqa: E402
from camwatch.vision.face import FaceAssessment, StubFaceRecognizer   # noqa: E402
from camwatch.vision.pose import FallAssessment, StubPoseEstimator, assess_pose   # noqa: E402
from camwatch.vision.vlm import StubVlm                    # noqa: E402

passed: list[str] = []


def make_env(**settings_kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-p1-"))
    settings = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"), **settings_kw)
    db = Database(settings.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return settings, db, space


def run_worker(rule: EventRule, *, pose=None, face=None, timeout: float = 6.0,
               detector=None, settings_kw=None):
    """启动 worker 并等待事件产生（正例立即返回；负例等到 timeout 再断言无事件）。

    - 等待用 wait_until 条件轮询，不再按固定 seconds 死等；
    - worker.start()/stop() 用 try/finally 包住，断言失败也不会泄漏线程/连接。
    """
    settings, db, space = make_env(**(settings_kw or {}))
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    detector = detector or StubDetector([["person"]])
    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "P1 自测命中"}])
    w = CameraWorker(
        cam, [rule], settings, db, detector, vlm,
        # 30fps 足够驱动 0.05s 级节拍，避免 60fps 在慢机器上无谓压满生产者线程
        stream_factory=lambda: SyntheticStream(fps=30),
        pose=pose, face=face,
    )
    w.start()
    try:
        wait_until(lambda: w.get_status().incidents >= 1, timeout=timeout)
        return w.get_status(), db, vlm, detector
    finally:
        w.stop()


def fast_rule(rid: str, **kw) -> EventRule:
    # 时序窗口刻意留宽（相对生产默认值）：测试只验证「会不会发生」，
    # 不依赖线程在 10ms 级窗口内必达；慢机器/CI 抖动下仍稳定。
    base = dict(
        id=rid, name=rid, trigger_classes=["person"], object_min_confidence=0.3,
        idle_interval_s=0.05, active_interval_s=0.05, pre_buffer_s=0.05,
        window_s=0.2, vlm_max_frames=3, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


# --------------------------------------------------------------------------- 1. 几何
def test_assess_pose_geometry():
    frame_shape = (360, 640, 3)

    # 直立：肩在上、髋在下，人框窄高
    standing = [[320, 80, 0.9]] * 17
    standing[5] = [300, 90, 0.9]; standing[6] = [340, 90, 0.9]
    standing[11] = [305, 200, 0.9]; standing[12] = [335, 200, 0.9]
    a = assess_pose(standing, (280, 70, 360, 340), frame_shape, threshold=0.6)

    # 横躺：肩与髋几乎同高，人框宽矮，髋部靠下
    lying = [[320, 260, 0.9]] * 17
    lying[5] = [200, 250, 0.9]; lying[6] = [200, 270, 0.9]
    lying[11] = [420, 252, 0.9]; lying[12] = [420, 272, 0.9]
    b = assess_pose(lying, (180, 230, 470, 300), frame_shape, threshold=0.6)

    assert not a.is_fall, f"直立不该判倒地: {a.as_dict()}"
    assert b.is_fall, f"横躺应判倒地: {b.as_dict()}"
    assert b.score > a.score, "倒地分应高于直立分"
    passed.append(f"姿态几何判据（直立 {a.score:.2f} / 横躺 {b.score:.2f}）")


# --------------------------------------------------------------------------- 2. 持续确认
def test_pose_requires_sustained():
    """单帧倒地不算数：确认时长未满足前 VLM 不应被调用，满足后放行。"""
    rule = fast_rule("fall", use_pose=True, pose_confirm_s=0.3, pose_fall_threshold=0.6)
    pose = StubPoseEstimator([{"is_fall": True, "score": 0.9}])
    st, db, vlm, detector = run_worker(rule, pose=pose, timeout=6.0)

    assert st.incidents >= 1, f"持续倒地后应产生事件，实际状态: {st.model_dump()}"
    assert pose.calls >= 2, f"应至少评估两次姿态才算确认，实际 {pose.calls}"
    inc = db.list_incidents()
    assert inc and "pose" in inc[0].evidence.get("gates", {}), f"证据里应带姿态依据: {inc[:1]}"
    assert inc[0].evidence["gates"]["pose"]["score"] > 0
    db.close()
    passed.append("姿态持续确认（pose_confirm_s 生效，证据带姿态分）")


# --------------------------------------------------------------------------- 3. 站立不触发
def test_pose_blocks_standing():
    rule = fast_rule("fall", use_pose=True, pose_confirm_s=0.05)
    pose = StubPoseEstimator([{"is_fall": False, "score": 0.1}])
    st, db, vlm, detector = run_worker(rule, pose=pose, timeout=1.5)

    assert st.incidents == 0, "没倒地不该产生事件"
    assert vlm.calls == 0, f"姿态未确认时不该调用 VLM，实际 {vlm.calls} 次"
    assert pose.calls >= 3, "应持续用姿态观察，而不是命中 person 就直接送 VLM"
    db.close()
    passed.append("姿态拦住误报（person 命中但未倒地，VLM 0 次）")


# --------------------------------------------------------------------------- 4. 家人不告警
def test_face_known_no_alert():
    rule = fast_rule("stranger", use_face=True, face_threshold=0.45)
    face = StubFaceRecognizer([{"known": True, "best_name": "妈妈", "similarity": 0.82}])
    st, db, vlm, detector = run_worker(rule, face=face, timeout=1.5)

    assert st.incidents == 0, "家人不该产生陌生人事件"
    assert vlm.calls == 0, "已确认是家人，不应再花 VLM 复核"
    assert face.calls >= 1
    db.close()
    passed.append("人脸拦住家人（命中家人库 → 0 次 VLM）")


# --------------------------------------------------------------------------- 5. 陌生人才告警
def test_face_unknown_triggers():
    rule = fast_rule("stranger", use_face=True, face_threshold=0.45)
    face = StubFaceRecognizer([{"known": False, "similarity": 0.18, "faces": 1}])
    st, db, vlm, detector = run_worker(rule, face=face, timeout=6.0)

    assert st.incidents >= 1, f"确认陌生人应告警，实际状态: {st.model_dump()}"
    inc = db.list_incidents()
    assert inc and "face" in inc[0].evidence.get("gates", {}), f"证据里应带人脸依据: {inc[:1]}"
    db.close()
    passed.append("人脸确认陌生人（低于阈值才放行，证据带相似度）")


# --------------------------------------------------------------------------- 6. 没检出人脸
def test_face_no_face_skips():
    rule = fast_rule("stranger", use_face=True)
    face = StubFaceRecognizer([{"faces": 0, "similarity": 0.0}])
    st, db, vlm, detector = run_worker(rule, face=face, timeout=1.5)

    assert st.incidents == 0, "没有清晰人脸时应跳过，避免背对时误报"
    assert vlm.calls == 0
    db.close()
    passed.append("背对/无脸时跳过（不误报）")


# --------------------------------------------------------------------------- 7. 缺组件退回 P0
def test_gate_missing_falls_back():
    rule = fast_rule("fall", use_pose=True, use_face=True)
    st, db, vlm, detector = run_worker(rule, pose=None, face=None, timeout=6.0)

    assert st.incidents >= 1, "没有注入姿态/人脸时，应退回 P0 的 YOLO 命中即触发"
    db.close()
    passed.append("组件缺失时退回 P0 行为（不至于整条管道停摆）")


# --------------------------------------------------------------------------- 8. 库空 + 开关开 → 陌生人
def test_face_empty_gallery_stranger_on():
    """家人库空 + face_empty_as_stranger=True（默认）：见到人即陌生人，放行落库。"""
    rule = fast_rule("stranger_empty_on", use_face=True, face_empty_as_stranger=True)
    # gallery_size=0 模拟家人库为空；识别器此时 known=False、unknown=False
    face = StubFaceRecognizer([{"faces": 1, "similarity": 0.0, "gallery_size": 0}])
    st, db, vlm, detector = run_worker(rule, face=face, timeout=6.0)

    assert st.incidents >= 1, f"库空且开关开启应视为陌生人并触发，实际: {st.model_dump()}"
    inc = db.list_incidents()
    gate = inc[0].evidence.get("gates", {}).get("face", {}) if inc else {}
    assert gate.get("gallery_empty") is True, f"证据应标注库空依据: {gate}"
    assert gate.get("empty_policy") == "stranger", f"证据应标注库空策略: {gate}"
    db.close()
    passed.append("家人库空 + 开关开启（默认）→ 见到人即陌生人，触发并标注依据")


# --------------------------------------------------------------------------- 9. 库空 + 开关关 → 跳过
def test_face_empty_gallery_stranger_off():
    """家人库空 + face_empty_as_stranger=False：沿用旧的库空跳过，不告警。"""
    rule = fast_rule("stranger_empty_off", use_face=True, face_empty_as_stranger=False)
    face = StubFaceRecognizer([{"faces": 1, "similarity": 0.0, "gallery_size": 0}])
    st, db, vlm, detector = run_worker(rule, face=face, timeout=1.5)

    assert st.incidents == 0, "库空且开关关闭时应跳过，不告警"
    assert vlm.calls == 0, "库空跳过时不该调用 VLM"
    db.close()
    passed.append("家人库空 + 开关关闭 → 跳过不告警（保留旧保守行为）")


# --------------------------------------------------------------------------- 10. 姿态误报防护
def test_pose_rejects_unreliable_keypoints():
    """高分但"躯干角度不可用 / 关键点不足"的帧不能放行到 VLM。

    现场复现：肩髋关键点不可见时 assess_pose 丢掉 0.50 夹角权重后归一化，
    分数退化成只看 person 框；站立且框偏宽的人也能凑到 0.6 以上白调一次 VLM。
    """
    rule = fast_rule("fall", use_pose=True, pose_confirm_s=0.05)
    pose = StubPoseEstimator([{
        "is_fall": True, "score": 0.95, "angle_deg": None, "keypoints_ok": 2,
    }])
    st, db, vlm, detector = run_worker(rule, pose=pose, timeout=1.5)

    assert st.incidents == 0, "证据不足的疑似倒地帧不该产生事件"
    assert vlm.calls == 0, f"证据不足时不该调用 VLM，实际 {vlm.calls} 次"
    assert pose.calls >= 3, "应继续用姿态观察，而不是直接放行"
    db.close()
    passed.append("姿态误报防护（角度不可用/关键点不足的高分帧被剔除，VLM 0 次）")


def test_pose_guard_can_be_disabled():
    """两个开关都关掉时退回旧行为，保证防护可回滚。"""
    rule = fast_rule("fall", use_pose=True, pose_confirm_s=0.05)
    pose = StubPoseEstimator([{
        "is_fall": True, "score": 0.95, "angle_deg": None, "keypoints_ok": 2,
    }])
    st, db, vlm, detector = run_worker(
        rule, pose=pose, timeout=6.0,
        settings_kw={"pose_require_angle": False, "pose_min_keypoints": 0},
    )

    assert st.incidents >= 1, "关闭防护后旧行为应能放行并产生事件"
    db.close()
    passed.append("姿态防护可回滚（两项关闭后恢复旧行为）")


if __name__ == "__main__":
    test_assess_pose_geometry()
    test_pose_requires_sustained()
    test_pose_blocks_standing()
    test_face_known_no_alert()
    test_face_unknown_triggers()
    test_face_no_face_skips()
    test_gate_missing_falls_back()
    test_face_empty_gallery_stranger_on()
    test_face_empty_gallery_stranger_off()
    test_pose_rejects_unreliable_keypoints()
    test_pose_guard_can_be_disabled()
    print("PASS:", " / ".join(passed))
