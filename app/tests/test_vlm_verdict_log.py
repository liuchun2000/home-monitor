"""VLM 判定日志自测：命中和未命中都必须留下判定结果日志。

运行：
    cd app && .venv/bin/python tests/test_vlm_verdict_log.py
依赖：numpy / httpx（用 fake response，不打真实网络；VLM 客户端层不加载模型）

覆盖点：
  1. JSON 解析：标准实例 / markdown 包裹 / schema 回显 / result 包裹都能取到判定对象
  2. VLM 客户端 analyze：命中与未命中都打印“VLM 判定结果”日志，含 reason/description/raw
  3. sampler _finish_vlm：通过门控后的 VLM 未命中也打印“VLM 最终判定”日志，
     且带人脸初筛匹配到的家人姓名
  4. 姿态门控放行时打印“姿态门控放行”，最终判定日志附姿态门控依据（可追溯为何调 VLM）
  5. 画面无人时人脸门控静默；face_independent 关闭后不跑全图人脸检测
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import wait_until  # noqa: E402

from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402
from camwatch.models import Camera, CameraRule, EventRule, Space  # noqa: E402
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import StubDetector  # noqa: E402
from camwatch.vision.face import FaceAssessment, StubFaceRecognizer  # noqa: E402
from camwatch.vision.pose import StubPoseEstimator  # noqa: E402
from camwatch.vision.vlm import (  # noqa: E402
    StubVlm, VlmClient, VlmVerdict, _extract_json, _find_verdict_object,
)
from camwatch.vision.vlm import logger as vlm_logger  # noqa: E402
from camwatch.pipeline.sampler import logger as sampler_logger  # noqa: E402

passed: list[str] = []


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


class _FakeHttp:
    def __init__(self, body: dict):
        self.body = body

    def post(self, *args, **kwargs):
        class _Resp:
            status_code = 200

            def json(self_inner):
                return self.body
        return _Resp()


def _client(body: dict) -> VlmClient:
    c = VlmClient(base_url="http://fake", api_key="x", model="fake")
    c._client = _FakeHttp(body)
    return c


def _completion(obj: dict) -> dict:
    return {"choices": [{"message": {"content": json.dumps(obj, ensure_ascii=False)}}]}


def _frame():
    import numpy as np
    return np.zeros((32, 32, 3), dtype="uint8")


def test_json_parse():
    cases = [
        ("标准实例", {"is_event": False, "confidence": 0.72, "reason": "家人", "description": "看手机"}),
        ("schema回显", {"type": "object", "properties": {"is_event": True, "confidence": 0.9, "reason": "陌生人"}}),
        ("result包裹", {"result": {"is_event": True, "confidence": 0.8, "reason": "徘徊"}}),
    ]
    for name, obj in cases:
        text = f"前言\n{json.dumps(obj, ensure_ascii=False)}\n后记"
        raw = _extract_json(text)
        verdict = _find_verdict_object(raw, "is_event")
        assert "is_event" in verdict, f"{name} 未取到判定对象"
    passed.append("JSON 解析：标准/回显/包裹三种结构都能取到判定对象")


def test_typed_value_wrapper_contract():
    """tokenhub 把每个字段包成 {"type","value"} 时，仍应解析为命中而非契约不匹配。"""
    wrapped = {
        "type": "object",
        "properties": {
            "is_event": {"type": "boolean", "value": True},
            "confidence": {"type": "number", "value": 0.9},
            "reason": {"type": "string", "value": "平躺倒地不起"},
            "description": {"type": "string", "value": "人物持续平躺"},
        },
    }
    cap = _Capture()
    old_level = vlm_logger.level
    vlm_logger.setLevel(logging.INFO)
    vlm_logger.addHandler(cap)
    try:
        verdict = _client(_completion(wrapped)).analyze(
            [_frame()], "prompt", {}, confidence_threshold=0.6
        )
        assert verdict.ok, f"不应判失败: {verdict.error}"
        assert verdict.is_event is True, verdict
        assert abs(verdict.confidence - 0.9) < 1e-6, verdict.confidence
        assert "倒地" in verdict.reason, verdict.reason
        assert not any("契约不匹配" in ln for ln in cap.lines), cap.lines
    finally:
        vlm_logger.removeHandler(cap)
        vlm_logger.setLevel(old_level)
    passed.append("解包 {\"type\",\"value\"}：tokenhub 包装格式解析为命中，非契约不匹配")


def test_client_logs_both_paths():
    cap = _Capture()
    old_level = vlm_logger.level
    vlm_logger.setLevel(logging.INFO)
    vlm_logger.addHandler(cap)
    try:
        for label, obj, expect in [
            ("命中", {"is_event": True, "confidence": 0.85, "reason": "陌生人", "description": "门口徘徊"}, "命中"),
            ("未命中", {"is_event": False, "confidence": 0.3, "reason": "家人", "description": "看手机"}, "未命中"),
        ]:
            cap.lines.clear()
            verdict = _client(_completion(obj)).analyze(
                [_frame()], "prompt", {}, confidence_threshold=0.6
            )
            assert verdict.is_event is (expect == "命中")
            assert any(
                "VLM 判定结果" in ln and expect in ln and obj["reason"] in ln
                for ln in cap.lines
            ), f"{label}路径未打印判定日志: {cap.lines}"
        # description 出现在 raw 日志里
        cap.lines.clear()
        _client(_completion({"is_event": True, "confidence": 0.9, "reason": "x", "description": "门口徘徊"})).analyze(
            [_frame()], "prompt", {}, confidence_threshold=0.6
        )
        assert any("门口徘徊" in ln for ln in cap.lines), "description 未进日志"
    finally:
        vlm_logger.removeHandler(cap)
        vlm_logger.setLevel(old_level)
    passed.append("VLM 客户端：命中/未命中都打印判定日志，含 reason/description/raw")


def test_sampler_logs_missed_with_face_match():
    """人脸放行 + VLM 未命中 → 仍应打印最终判定日志，含人脸匹配到的家人。"""
    cap = _Capture()
    old_level = sampler_logger.level
    sampler_logger.setLevel(logging.INFO)
    sampler_logger.addHandler(cap)
    try:
        tmp = Path(tempfile.mkdtemp(prefix="camwatch-vlog-"))
        settings = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"))
        db = Database(settings.db_path)
        space = Space(name="客厅")
        db.save_space(space)
        rule = EventRule(
            id="stranger", name="陌生人", trigger_classes=["person"],
            object_min_confidence=0.3, idle_interval_s=0.05, active_interval_s=0.05,
            pre_buffer_s=0.05, window_s=0.2, vlm_max_frames=3, cooldown_s=0.0,
            confidence_threshold=0.5, save_evidence=False, use_face=True,
        )
        cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
        # 人脸判陌生人（放行）；VLM 未命中 → 不应生成事件，但必须留日志
        face = StubFaceRecognizer([{"known": False, "similarity": 0.2, "best_name": "我侧"}])
        vlm = StubVlm([{"is_event": False, "confidence": 0.3, "reason": "是家人，神态自然"}])
        w = CameraWorker(
            cam, [rule], settings, db, StubDetector([["person"]]), vlm,
            stream_factory=lambda: SyntheticStream(fps=30), face=face,
        )
        w.start()
        try:
            wait_until(lambda: any("VLM 最终判定" in ln for ln in cap.lines), timeout=6.0)
        finally:
            w.stop()
            db.close()
        hits = [ln for ln in cap.lines if "VLM 最终判定" in ln]
        assert hits, "门控放行后没有打印 VLM 最终判定日志"
        assert "未命中" in hits[0], hits[0]
        assert "逐脸匹配家人=我侧" in hits[0], hits[0]
        assert "是家人" in hits[0], hits[0]
    finally:
        sampler_logger.removeHandler(cap)
        sampler_logger.setLevel(old_level)
    passed.append("sampler：人脸放行 + VLM 未命中也打印最终判定日志，含匹配家人与 reason")


def test_pose_gate_logs_and_final_verdict_carry_pose():
    """姿态放行日志 + 最终判定日志都要能回答"为什么这轮调了 VLM"。"""
    cap = _Capture()
    old_level = sampler_logger.level
    sampler_logger.setLevel(logging.INFO)
    sampler_logger.addHandler(cap)
    try:
        tmp = Path(tempfile.mkdtemp(prefix="camwatch-plog-"))
        settings = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"))
        db = Database(settings.db_path)
        space = Space(name="客厅")
        db.save_space(space)
        rule = EventRule(
            id="fall", name="摔倒", trigger_classes=["person"],
            object_min_confidence=0.3, idle_interval_s=0.05, active_interval_s=0.05,
            pre_buffer_s=0.05, window_s=0.2, vlm_max_frames=3, cooldown_s=0.0,
            confidence_threshold=0.5, save_evidence=False,
            use_pose=True, pose_confirm_s=0.05, pose_fall_threshold=0.6,
        )
        cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
        pose = StubPoseEstimator([{"is_fall": True, "score": 0.9}])
        vlm = StubVlm([{"is_event": False, "confidence": 0.1, "reason": "画面中人物始终站立"}])
        w = CameraWorker(
            cam, [rule], settings, db, StubDetector([["person"]]), vlm,
            stream_factory=lambda: SyntheticStream(fps=30), pose=pose,
        )
        w.start()
        try:
            wait_until(lambda: any("VLM 最终判定" in ln for ln in cap.lines), timeout=6.0)
        finally:
            w.stop()
            db.close()
        hits = [ln for ln in cap.lines if "VLM 最终判定" in ln]
        assert hits, "门控放行后没有打印 VLM 最终判定日志"
        assert "姿态门控依据=score=" in hits[0], hits[0]
        assert "有效关键点=" in hits[0] and "持续=" in hits[0], hits[0]
        assert any("姿态门控放行" in ln and "score=0.90" in ln for ln in cap.lines), cap.lines
    finally:
        sampler_logger.removeHandler(cap)
        sampler_logger.setLevel(old_level)
    passed.append("姿态门控：放行日志与最终判定日志都带姿态依据")


def _no_face_scenario(*, detector_script, face_independent=True, no_face_log=False):
    """跑一小段 stranger 规则，返回 (人脸检测调用数, 捕获到的日志行)。"""
    cap = _Capture()
    old_level = sampler_logger.level
    sampler_logger.setLevel(logging.DEBUG)  # 连 DEBUG 也捕获，便于验证开关
    sampler_logger.addHandler(cap)
    try:
        tmp = Path(tempfile.mkdtemp(prefix="camwatch-noface-"))
        settings = Settings(
            db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
            face_independent=face_independent, face_no_face_log=no_face_log,
        )
        db = Database(settings.db_path)
        space = Space(name="客厅")
        db.save_space(space)
        rule = EventRule(
            id="stranger", name="陌生人", trigger_classes=["person"],
            object_min_confidence=0.3, idle_interval_s=0.05, active_interval_s=0.05,
            pre_buffer_s=0.05, window_s=0.2, vlm_max_frames=3, cooldown_s=0.0,
            confidence_threshold=0.5, save_evidence=False,
            use_face=True, face_threshold=0.45,
        )
        cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
        face = StubFaceRecognizer([{"faces": 0, "similarity": 0.0}])
        vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "x"}])
        w = CameraWorker(
            cam, [rule], settings, db, StubDetector(detector_script), vlm,
            stream_factory=lambda: SyntheticStream(fps=30), face=face,
        )
        w.start()
        try:
            if face_independent:
                # 走人脸检测链路：等到至少两轮巡检跑过
                wait_until(lambda: face.calls >= 2, timeout=4.0)
            else:
                # 该场景不跑人脸检测：等到 worker 至少巡检两轮即可
                wait_until(lambda: w.get_status().samples_total >= 2, timeout=4.0)
        finally:
            w.stop()
            db.close()
        return face.calls, list(cap.lines)
    finally:
        sampler_logger.removeHandler(cap)
        sampler_logger.setLevel(old_level)


def test_no_face_quiet_when_frame_empty():
    """画面无人（YOLO 无 person + 人脸 0 张）默认完全静默，但仍保留 P3 全图兜底。"""
    calls, lines = _no_face_scenario(detector_script=[[]])
    assert calls >= 2, "默认仍应每巡检点跑一次全图人脸检测（P3 兜底）"
    assert not any("未检出人脸" in ln or "未检出可用人脸" in ln for ln in lines), lines
    passed.append("画面无人：不打印任何无人脸日志（默认静默，兜底仍保留）")


def test_no_face_log_switch_and_person_hint():
    """打开开关可见 DEBUG；YOLO 真检出 person 时才是准确的诊断 INFO。"""
    calls, lines = _no_face_scenario(detector_script=[[]], no_face_log=True)
    assert any("未检出人脸，跳过人脸比对" in ln for ln in lines), lines

    calls2, lines2 = _no_face_scenario(detector_script=[["person"]])
    assert any("YOLO 检出 person 但未检出可用人脸" in ln for ln in lines2), lines2
    assert not any("识别到人但未检出可用人脸" in ln for ln in lines2), "旧误导文案不应再出现"
    passed.append("无人脸日志：开关可控，且只在 YOLO 真检出 person 时打印准确措辞")


def test_face_independent_off_skips_detection():
    """关闭 P3 兜底后，画面无人时整轮跳过，连全图人脸检测都不跑。"""
    calls, lines = _no_face_scenario(detector_script=[[]], face_independent=False)
    assert calls == 0, f"关闭兜底后不该跑人脸检测，实际 {calls} 次"
    assert not any("未检出人脸" in ln for ln in lines), lines
    passed.append("face_independent=0：画面无人时不跑检测、不打印")


if __name__ == "__main__":
    test_json_parse()
    test_typed_value_wrapper_contract()
    test_client_logs_both_paths()
    test_sampler_logs_missed_with_face_match()
    test_pose_gate_logs_and_final_verdict_carry_pose()
    test_no_face_quiet_when_frame_empty()
    test_no_face_log_switch_and_person_hint()
    test_face_independent_off_skips_detection()
    print("PASS:", " / ".join(passed))
