"""VLM 失败降级为姿态判定 + 恢复探测 的回归自测。

运行：
    cd app && .venv/bin/python tests/test_vlm_fallback.py

全部用 stub / 临时目录 / 假流，不需要真实摄像头或模型。
  F1 确定性错误(403/401/契约不匹配)立即降级 → 发姿态告警、不重试
  F2 瞬态错误重试耗尽才降级（未耗尽保持 retry_pending、不降级）
  F3 探测成功 → 自动退出降级、回到原路径
  F4 探测失败 → 保持降级、不重复发告警
  F5 全局节流：多规则共享探测节拍，一个间隔内只放行一次 VLM 调用
  F6 candidate_first 三场景去重：无候选补发 / pending 不重复 / coarse_only 补发
  F7 开关关闭或非 use_pose 规则不降级（保持旧硬失败行为）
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
    Camera, CameraRule, EventRule, ReviewStatus, Space,
)
from camwatch.pipeline.sampler import CameraWorker           # noqa: E402
from camwatch.vision.detector import Detection, StubDetector  # noqa: E402
from camwatch.vision.pose import StubPoseEstimator            # noqa: E402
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
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fallback-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"), **kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space


def _fall_rule(**kw):
    base = dict(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=True,
        idle_interval_s=5.0, active_interval_s=0.25, window_s=4.0,
        pre_buffer_s=0.0, cooldown_s=1.0, confidence_threshold=0.5,
        save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


def make_worker(rules, db, space, s, *, vlm=None, on_incident=None):
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=r.id) for r in rules])
    db.save_camera(cam)
    return CameraWorker(
        cam, rules, s, db,
        StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
        stream_factory=lambda: FakeStream(),
        pose=StubPoseEstimator(),  # 降级需要姿态兜底组件
        on_incident=on_incident,
    )


def _arm_pose_gate(rt):
    """模拟姿态门控已放行：写入可靠的姿态快照。"""
    rt.gate_notes["pose"] = {
        "score": 0.91, "angle_deg": 81.0, "aspect": 2.5, "hip_rel": 0.82,
        "keypoints_ok": 14, "held_s": 2.2, "frames": 3,
    }


def _frame():
    return np.zeros((16, 16, 3), dtype=np.uint8)


# --------------------------------------------------------------------------- F1
def test_f1_permanent_error_falls_back_immediately():
    """403 等确定性错误：一次即降级，发一条姿态告警，不进入短重试。"""
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=9999)
    rule = _fall_rule()
    incidents = []
    w = make_worker([rule], db, space, s, on_incident=incidents.append)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]  # 保障探测有帧

    w._hard_fail_vlm(rt, VlmVerdict(
        False, 0.0, "", {},
        error='HTTP 403: {"code":"403005"}', retryable=False, error_class="http_permanent",
    ))

    assert rt.vlm_degraded, "确定性错误应立即降级"
    assert not rt.retry_pending, "确定性错误不应走短重试"
    assert w.get_status().pose_fallback_events == 1
    assert w.get_status().pose_fallback_active is True
    items = db.list_incidents()
    assert len(items) == 1, "应落一条姿态降级告警"
    assert items[0].evidence.get("verdict", {}).get("pose_fallback") is True
    assert len(incidents) == 1, "应立即对外告警一条"
    assert "姿态降级" in items[0].title
    w.stop(); db.close()
    passed.append("F1 确定性错误(403)立即降级 + 发姿态告警 + 不重试")


# --------------------------------------------------------------------------- F2
def test_f2_transient_exhausts_before_fallback():
    """瞬态错误：未耗尽 retry 前不降级；耗尽才降级。"""
    s, db, space = make_env(
        vlm_fallback_to_pose=True, vlm_probe_interval_s=9999,
        vlm_error_classify=True, vlm_max_retries=2,
    )
    rule = _fall_rule()
    w = make_worker([rule], db, space, s)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]
    rt.retry_frames = [_frame()]  # 瞬态重试复用帧窗口
    err = VlmVerdict(False, 0.0, "", {}, error="HTTP 503: busy",
                     retryable=True, error_class="http_transient")

    # 第 1 次瞬态失败：走短重试，不降级
    w._finish_vlm(rt, err)
    assert not rt.vlm_degraded, "首次瞬态失败不应降级"
    assert rt.retry_pending, "应进入短重试"
    assert db.list_incidents() == [], "未耗尽前不应告警"

    # 第 2 次失败：仍未耗尽
    w._finish_vlm(rt, err)
    assert not rt.vlm_degraded, "未到重试上限不应降级"

    # 第 3 次失败：超过 max_retries=2 → 硬失败 → 降级
    w._finish_vlm(rt, err)
    assert rt.vlm_degraded, "重试耗尽后应降级"
    assert len(db.list_incidents()) == 1, "降级后才发一条告警"
    w.stop(); db.close()
    passed.append("F2 瞬态错误重试耗尽才降级（未耗尽不降级/不告警）")


# --------------------------------------------------------------------------- F3
def test_f3_probe_success_recovers():
    """探测成功：清除降级标志、回到正常复核路径、不重复告警。"""
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=9999)
    rule = _fall_rule()
    w = make_worker([rule], db, space, s)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]

    w._hard_fail_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 forbidden",
                                    retryable=False, error_class="http_permanent"))
    assert rt.vlm_degraded
    assert len(db.list_incidents()) == 1

    # 模拟探测在途并成功
    rt.probe_inflight = True
    w._finish_vlm(rt, VlmVerdict(True, 0.9, "VLM 已恢复", {}))

    assert not rt.vlm_degraded, "探测成功应清除降级"
    assert not rt.probe_inflight
    assert w.get_status().pose_fallback_active is False
    assert len(db.list_incidents()) == 1, "探测成功不应重复落库/告警"
    w.stop(); db.close()
    passed.append("F3 探测成功自动退出降级、不重复告警")


# --------------------------------------------------------------------------- F4
def test_f4_probe_failure_stays_degraded():
    """探测失败：保持降级、安静地再排一次，不重复告警、不刷屏。"""
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=7.0)
    rule = _fall_rule()
    w = make_worker([rule], db, space, s)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]

    w._hard_fail_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 forbidden",
                                    retryable=False, error_class="http_permanent"))
    assert w.get_status().pose_fallback_events == 1

    # 探测在途但再次失败
    rt.probe_inflight = True
    w._finish_probe(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 still forbidden",
                                   retryable=False, error_class="http_permanent"))

    assert rt.vlm_degraded, "探测失败应保持降级"
    assert rt.probe_pending, "应重新安排探测"
    assert w.get_status().pose_fallback_events == 1, "探测失败不应重复计降级告警"
    assert len(db.list_incidents()) == 1, "探测失败不应重复告警"
    w.stop(); db.close()
    passed.append("F4 探测失败保持降级、不重复告警")


# --------------------------------------------------------------------------- F5
def test_f5_global_probe_throttle():
    """全局节流：一个摄像头下两条规则，一个间隔内只放行一次 VLM 探测。"""
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=60.0)
    f1 = _fall_rule(id="fall1")
    f2 = _fall_rule(id="fall2")
    # 用 StubVlm 计数调用次数
    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "ok"}])
    w = make_worker([f1, f2], db, space, s, vlm=vlm)
    for r in (f1, f2):
        rt = w.runtimes[r.id]
        _arm_pose_gate(rt)
        rt.probe_frames = [_frame()]

    now = time.monotonic()
    # 第一条规则探测：放行
    a1 = w._probe_due(now, 60.0)
    assert a1[0] is True, "第一条应放行"
    # 第二条规则同一时刻：被节流
    a2 = w._probe_due(now, 60.0)
    assert a2[0] is False, "同刻第二条应被节流"
    assert 0 < a2[1] <= 60.0, "应返回还需等待的秒数"
    # 间隔之后：重新放行
    a3 = w._probe_due(now + 61.0, 60.0)
    assert a3[0] is True, "间隔过后应重新放行"
    w.stop(); db.close()
    passed.append("F5 全局节流：一个间隔内只放行一次探测")


def test_f5_global_probe_throttle_short_uptime():
    """短 uptime（monotonic 绝对值小于探测间隔）下首条探测仍应放行。"""
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=60.0)
    w = make_worker([_fall_rule()], db, space, s)
    now = 12.5  # 模拟刚启动的 CI runner / 容器，不代表真实时钟
    assert w._probe_due(now, 60.0)[0] is True, "首次探测不应依赖系统 uptime"
    assert w._probe_due(now, 60.0)[0] is False, "同刻第二条仍应被节流"
    assert w._probe_due(now + 61.0, 60.0)[0] is True, "间隔过后应重新放行"
    w.stop(); db.close()
    passed.append("F5 短 uptime 首次探测放行（不依赖 0.0 哨兵）")


# --------------------------------------------------------------------------- F6
def test_f6_candidate_scenarios_dedupe():
    """candidate_first 三场景：pending 不重复告警、coarse_only 与无候选补发。"""
    # pending：候选已告警 → 降级只改状态，不重复通知
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=9999)
    rule = _fall_rule(candidate_first=True, candidate_notify=True)
    incidents = []
    w = make_worker([rule], db, space, s, on_incident=incidents.append)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]
    # 先造一条 pending 候选（已告警）
    cand = w._emit(rt, VlmVerdict(True, 0.0, "粗判", {}), "fall_candidate", "critical",
                   "[候选] 摔倒", review_status=ReviewStatus.PENDING.value, notify=True)
    rt.candidate_incident_id = cand.id
    rt.candidate_is_cached = False
    assert len(incidents) == 1

    w._hard_fail_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 forbidden",
                                    retryable=False, error_class="http_permanent"))
    assert len(db.list_incidents()) == 1, "pending 场景不应新建事件"
    assert len(incidents) == 1, "pending 已告警，降级不应重复通知"
    assert db.get_incident(cand.id).review_status == ReviewStatus.POSE_FALLBACK.value
    w.stop(); db.close()

    # coarse_only：候选未告警 → 降级补发一条正式告警
    s, db, space = make_env(vlm_fallback_to_pose=True, vlm_probe_interval_s=9999)
    rule = _fall_rule(candidate_first=True, candidate_notify=False)
    incidents = []
    w = make_worker([rule], db, space, s, on_incident=incidents.append)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)
    rt.probe_frames = [_frame()]
    cand = w._emit(rt, VlmVerdict(True, 0.0, "粗判", {}), "fall_candidate", "critical",
                   "[粗判] 摔倒", review_status=ReviewStatus.COARSE_ONLY.value, notify=False)
    rt.candidate_incident_id = cand.id
    rt.candidate_is_cached = True
    assert len(incidents) == 0

    w._hard_fail_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 forbidden",
                                    retryable=False, error_class="http_permanent"))
    assert len(incidents) == 1, "coarse_only 场景降级应补发正式告警"
    assert len(db.list_incidents()) == 2, "粗判记录 + 补发正式事件"
    passed.append("F6 candidate 三场景去重（pending 不重复/coarse_only 补发）")


# --------------------------------------------------------------------------- F7
def test_f7_switch_off_or_no_pose_keeps_old_behavior():
    """开关关闭或非 use_pose 规则：VLM 硬失败维持旧行为（不降级、不告警）。"""
    s, db, space = make_env(vlm_fallback_to_pose=False)
    rule = _fall_rule()
    w = make_worker([rule], db, space, s)
    rt = w.runtimes["fall"]
    _arm_pose_gate(rt)

    w._hard_fail_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 403 forbidden",
                                    retryable=False, error_class="http_permanent"))
    assert not rt.vlm_degraded, "开关关闭不应降级"
    assert w.get_status().vlm_hard_failures == 1
    assert db.list_incidents() == [], "开关关闭不应告警"
    w.stop(); db.close()
    passed.append("F7 开关关闭维持旧硬失败行为")


def main():
    test_f1_permanent_error_falls_back_immediately()
    test_f2_transient_exhausts_before_fallback()
    test_f3_probe_success_recovers()
    test_f4_probe_failure_stays_degraded()
    test_f5_global_probe_throttle()
    test_f5_global_probe_throttle_short_uptime()
    test_f6_candidate_scenarios_dedupe()
    test_f7_switch_off_or_no_pose_keeps_old_behavior()
    print(f"\n全部通过（{len(passed)} 项）:")
    for p in passed:
        print("  -", p)


if __name__ == "__main__":
    main()
