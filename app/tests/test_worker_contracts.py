"""CameraWorker 关键方法的行为契约快照（阶段0 安全网）。

这是阶段2 拆分 CameraWorker 的比对基线：四个方法 _step_rule / _face_gate /
_finish_vlm / _emit 的"给定输入 → 断言输出"被固化为契约。拆类时把实现机械搬到
协作对象后，这些断言必须原样通过；若某条失败，说明搬运改变了行为。

约定：不依赖任何旧测试脚本（不 import 它们），只用 conftest.tmp_env + 生产代码的
Stub 组件，因此 pytest 任意顺序收集都稳定。所有断言覆盖的是**对外可见语义**
（事件落库字段、runtime 状态迁移、通知回调），不是内部实现细节，便于重构后复用。

运行：
    cd app && .venv/bin/python -m pytest tests/test_worker_contracts.py -q
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.models import (  # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, ReviewStatus, TriggerMode,
)
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.vision.detector import StubDetector  # noqa: E402
from camwatch.vision.vlm import StubVlm, VlmVerdict  # noqa: E402


# --------------------------------------------------------------------------- helpers
def _rule(**kw: Any) -> EventRule:
    base = dict(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=False,
        idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05,
        pre_buffer_s=0.0, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


def _make_worker(
    settings: Any, db: Any, space: Any, rule: EventRule,
    *, vlm: Any = None, detector: Any = None, on_incident: Any = None,
) -> CameraWorker:
    cam = Camera(name="客厅", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    return CameraWorker(
        cam, [rule], settings, db,
        detector or StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "确认摔倒"}]),
        stream_factory=lambda: _NoopStream(),
        on_incident=on_incident,
    )


class _NoopStream:
    is_opened = False
    health: dict = {}

    def close(self) -> None:
        pass

    def open(self) -> bool:
        return True

    def read(self, latest: bool = False) -> Any:
        return None


def _person_det() -> list[Any]:
    from camwatch.vision.detector import Detection

    return [Detection(class_name="person", confidence=0.9, bbox=(0, 0, 20, 20))]


def _frame() -> Any:
    return np.zeros((16, 16, 3), dtype=np.uint8)


# --------------------------------------------------------------------------- 契约 1：_step_rule
def test_contract_step_rule_gate_pass_triggers(tmp_env: tuple[Any, Any, Any]) -> None:
    """门控通过（YOLO 命中 person）后进入 TRIGGERED，且不落库（等 VLM 复核）。"""
    s, db, space = tmp_env
    rule = _rule()
    w = _make_worker(s, db, space, rule)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    try:
        w._step_rule(rt, t0, _frame(), _person_det(), t0)
        assert rt.state == PipelineState.TRIGGERED, "命中 person 应进入 TRIGGERED 采样态"
        assert len(db.list_incidents()) == 0, "门控通过阶段不应提前落库"
        # 注意：window 由下一次 TRIGGERED 步进（过 active_interval_s）经 _build_window 填充，
        # 首步只置触发态与 trigger_ts，此刻为空是正确语义。
    finally:
        w.stop()


def test_contract_step_rule_idle_no_detection(tmp_env: tuple[Any, Any, Any]) -> None:
    """无关联物命中时保持 IDLE，不积累窗口、不提交 VLM。"""
    s, db, space = tmp_env
    rule = _rule()
    w = _make_worker(s, db, space, rule)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    try:
        w._step_rule(rt, t0, _frame(), [], t0)
        assert rt.state == PipelineState.IDLE
        assert not rt.window, "无命中不应积累窗口"
        assert rt.vlm_future is None
    finally:
        w.stop()


# --------------------------------------------------------------------------- 契约 2：_face_gate
def test_contract_face_gate_no_face_component_passes(tmp_env: tuple[Any, Any, Any]) -> None:
    """无人脸组件（降级）时门控放行，交给纯 VLM 判断。"""
    s, db, space = tmp_env
    rule = _rule(use_face=True, face_threshold=0.5)
    w = _make_worker(s, db, space, rule)
    w.face = None  # deps 在组件不可用时正是这样注入
    rt = w.runtimes["fall"]
    try:
        passed, note = w._face_gate(rt, 1.0, _frame(), _person_det())
        assert passed is True, "无人脸组件应退回 P0 纯 VLM，放行"
        assert note == ""
        assert rt.face_decision == "skip"
    finally:
        w.stop()


# --------------------------------------------------------------------------- 契约 3：_finish_vlm
def test_contract_finish_vlm_hit_emits_and_cooldown(tmp_env: tuple[Any, Any, Any]) -> None:
    """VLM 命中 → 落库一条正式事件（标题/detail 用 VLM 结论）+ 进入冷却。"""
    s, db, space = tmp_env
    rule = _rule(cooldown_s=1.0)
    notified: list[Any] = []
    w = _make_worker(s, db, space, rule, on_incident=notified.append)
    rt = w.runtimes["fall"]
    rt.trigger_ts = time.monotonic()
    verdict = VlmVerdict(True, 0.9, "确认有人倒地", {"is_event": True, "confidence": 0.9})
    try:
        w._finish_vlm(rt, verdict)
        items = db.list_incidents()
        assert len(items) == 1, "命中应落库一条事件"
        ev = items[0]
        assert ev.incident_type == "fall" and ev.rule_id == "fall"
        # 契约：标题是「规则名：VLM reason」，detail 是纯 reason。
        assert ev.title == "摔倒：确认有人倒地" and ev.detail == "确认有人倒地"
        assert ev.evidence["confidence"] == 0.9
        assert ev.evidence["verdict"] == verdict.raw
        assert ev.coarse_notified is True
        assert len(notified) == 1 and notified[0].id == ev.id
        assert rt.state == PipelineState.COOLDOWN
        assert rt.cooldown_until > 0
        assert rt.vlm_errors == 0
    finally:
        w.stop()


def test_contract_finish_vlm_miss_no_emit(tmp_env: tuple[Any, Any, Any]) -> None:
    """VLM 未命中 → 不落库、回巡检（无冷却时）、不通知。"""
    s, db, space = tmp_env
    rule = _rule(cooldown_s=0.0)
    notified: list[Any] = []
    w = _make_worker(s, db, space, rule, on_incident=notified.append)
    rt = w.runtimes["fall"]
    try:
        w._finish_vlm(rt, VlmVerdict(False, 0.2, "只是躺在沙发", {}))
        assert len(db.list_incidents()) == 0, "未命中不应落库"
        assert not notified, "未命中不应通知"
        assert rt.state == PipelineState.IDLE
        assert rt.vlm_errors == 0
    finally:
        w.stop()


def test_contract_finish_vlm_error_increments_counter(tmp_env: tuple[Any, Any, Any]) -> None:
    """VLM 失败 → 累计错误计数、不落库、不通知（可重试走短冷却）。"""
    s, db, space = tmp_env
    rule = _rule(cooldown_s=1.0)
    w = _make_worker(s, db, space, rule)
    rt = w.runtimes["fall"]
    err = VlmVerdict(
        False, 0.0, "", {}, error="HTTP 503: busy",
        retryable=True, error_class="http_transient",
    )
    try:
        w._finish_vlm(rt, err)
        assert len(db.list_incidents()) == 0
        assert rt.vlm_errors == 1, "失败应累计计数"
        assert rt.state == PipelineState.COOLDOWN, "瞬态失败走短重试冷却"
    finally:
        w.stop()


# --------------------------------------------------------------------------- 契约 4：_emit
def test_contract_emit_field_shape(tmp_env: tuple[Any, Any, Any]) -> None:
    """_emit 落库的证据字段形状：延迟分解、窗口计数、门控快照、verdict 原样。"""
    s, db, space = tmp_env
    rule = _rule()
    w = _make_worker(s, db, space, rule)
    rt = w.runtimes["fall"]
    rt.trigger_ts = time.monotonic()
    rt.vlm_elapsed_s = 1.5
    rt.vlm_queue_wait_s = 0.2
    rt.vlm_inference_s = 1.3
    rt.vlm_frames_sent = 2
    rt.gate_notes["pose"] = {"score": 0.9}
    verdict = VlmVerdict(True, 0.88, "倒地", {"is_event": True, "confidence": 0.88})
    try:
        inc = w._emit(rt, verdict, "fall", "critical", "摔倒告警")
        ev = inc.evidence
        # 稳定字段：这些是下游（前端/API/评估）依赖的契约，拆类后必须保持。
        assert ev["confidence"] == 0.88
        assert ev["verdict"] == verdict.raw
        assert ev["vlm_elapsed_s"] == 1.5
        assert ev["vlm_queue_wait_s"] == 0.2
        assert ev["vlm_inference_s"] == 1.3
        assert ev["vlm_frames"] == 2
        assert ev["gates"] == {"pose": {"score": 0.9}}
        assert inc.is_candidate is False
        assert inc.review_status == ""
        assert inc.coarse_notified is True
    finally:
        w.stop()


def test_contract_emit_candidate_review_fields(tmp_env: tuple[Any, Any, Any]) -> None:
    """_emit 传 review_status 时：一等字段 + evidence 副本同时写入候选/复核态。"""
    s, db, space = tmp_env
    rule = _rule()
    w = _make_worker(s, db, space, rule)
    rt = w.runtimes["fall"]
    rt.trigger_ts = time.monotonic()
    verdict = VlmVerdict(True, 0.7, "疑似", {})
    try:
        inc = w._emit(
            rt, verdict, "fall", "warning", "候选",
            review_status=ReviewStatus.PENDING.value, notify=False,
        )
        assert inc.is_candidate is True
        assert inc.review_status == ReviewStatus.PENDING.value
        assert inc.evidence["review_status"] == ReviewStatus.PENDING.value
        assert inc.evidence["candidate_first"] is True
        assert inc.coarse_notified is False, "notify=False 时落库但不告警"
    finally:
        w.stop()


# --------------------------------------------------------------------------- 阶段3：纯计算 helper
def test_contract_face_note_summary_pure() -> None:
    """_face_note_summary 从人脸快照算出逐脸名/相似度文案/一致性，纯函数无副作用。"""
    from camwatch.pipeline.worker_parts._vlm import _face_note_summary

    note = {
        "best_name": "家人", "similarity": 0.72,
        "per_face": [{"best_name": "家人"}, {"best_name": "访客"}, {"best_name": ""}],
        "_decision": "stranger",
    }
    names, sim_text, agreement = _face_note_summary(note, is_event=False)
    assert names == "家人、访客", "逐脸名应去重去空并排序"
    assert "家人 sim=0.72" in sim_text
    # agreement = (face_stranger == is_event)：人脸判陌生人、VLM 未命中 → 不一致
    assert agreement == "不一致", "人脸陌生人 + VLM 未命中 = 不一致"
    assert _face_note_summary(note, is_event=True)[2] == "一致"
    assert _face_note_summary({}, False)[2] == "无人脸门控"


def test_contract_pose_gate_text_pure() -> None:
    """_pose_gate_text 只拼日志文案，空快照返回空串。"""
    from camwatch.pipeline.worker_parts._vlm import _pose_gate_text

    assert _pose_gate_text({}) == ""
    text = _pose_gate_text({"score": 0.91, "angle_deg": 80.2, "aspect": 2.89})
    assert "score=0.91" in text and "躯干=80°" in text and "宽高比=2.89" in text


def test_contract_classify_per_face_pure() -> None:
    """_classify_per_face 三档分类：sim<ceiling 陌生人，>=ceiling 不确定，known 跳过。"""
    from camwatch.pipeline.worker_parts._gate import _classify_per_face

    faces = [
        {"best_name": "A", "similarity": 0.1, "known": False},
        {"best_name": "B", "similarity": 0.3, "known": False},
        {"best_name": "C", "similarity": 0.9, "known": True},
    ]
    strangers, uncertain, unmatched = _classify_per_face(faces, 0.2)
    assert [p["best_name"] for p in strangers] == ["A"]
    assert [p["best_name"] for p in uncertain] == ["B"]
    assert [p["best_name"] for p in unmatched] == ["A", "B"]


def test_contract_face_detail_lines_pure() -> None:
    """_face_detail_lines 逐脸文案，空 best_name 用「未知」。"""
    from camwatch.pipeline.worker_parts._gate import _face_detail_lines

    text = _face_detail_lines([
        {"best_name": "家人", "similarity": 0.72},
        {"best_name": "", "similarity": 0.11},
    ])
    assert "家人(sim=0.72)" in text and "未知(sim=0.11)" in text


def test_contract_top_reference_photos_pure() -> None:
    """_top_reference_photos 按余弦相似度取全局 top-K，top_k<=0 返回空。"""
    import numpy as np
    from camwatch.vision.face import _top_reference_photos

    emb = np.array([1.0, 0.0], dtype="float32")
    gallery = {
        "家人": {"photos": [
            {"emb": np.array([1.0, 0.0], dtype="float32"), "path": "a.jpg"},
            {"emb": np.array([0.9, 0.1], dtype="float32"), "path": "b.jpg"},
        ]},
        "邻居": {"photos": [
            {"emb": np.array([0.2, 0.98], dtype="float32"), "path": "c.jpg"},
        ]},
    }
    top = _top_reference_photos(emb, gallery, 2)
    assert len(top) == 2
    assert top[0]["name"] == "家人" and top[0]["similarity"] > 0.85
    assert top[0]["path"] in ("a.jpg", "b.jpg")
    assert _top_reference_photos(emb, gallery, 0) == []
    assert _top_reference_photos(None, gallery, 3) == []


def test_contract_gate_source_text_pure() -> None:
    """_gate_source_text 算出触发来源与门控依据文案，纯计算。"""
    from camwatch.pipeline.worker_parts._schedule import _gate_source_text

    class _D:
        def __init__(self, c): self.class_name = c

    # YOLO 命中
    src, gate = _gate_source_text([_D("person"), _D("person")], {}, False, False)
    assert "YOLO 命中关联物 [person]" in src and gate == ""
    # 姿态门控
    src, gate = _gate_source_text([], {"pose": {"score": 0.9}}, True, False)
    assert "姿态模型检出" in src and "姿态确认倒地(0.9)" in gate
    # 人脸库空
    _, gate = _gate_source_text([_D("person")], {"face": {"gallery_empty": True}}, False, False)
    assert "家人库空" in gate
    # 人脸确认陌生人
    _, gate = _gate_source_text(
        [_D("person")],
        {"face": {"stranger": {"similarity": 0.12}, "vote_frames": 3, "unknown_band": 0.24}},
        False, False,
    )
    assert "人脸确认陌生人(sim=0.12" in gate and "跨帧 3 票" in gate


if __name__ == "__main__":
    # 也支持直接运行（与旧脚本习惯一致）；pytest 下由 fixture 注入 tmp_env。
    import pytest as _pytest

    raise SystemExit(_pytest.main([__file__, "-q"]))
