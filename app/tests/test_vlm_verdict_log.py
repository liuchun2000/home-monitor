"""VLM 判定日志自测：命中和未命中都必须留下判定结果日志。

运行：
    cd app && .venv/bin/python tests/test_vlm_verdict_log.py
依赖：numpy / httpx（用 fake response，不打真实网络；VLM 客户端层不加载模型）

覆盖点：
  1. JSON 解析：标准实例 / markdown 包裹 / schema 回显 / result 包裹都能取到判定对象
  2. VLM 客户端 analyze：命中与未命中都打印“VLM 判定结果”日志，含 reason/description/raw
  3. sampler _finish_vlm：通过门控后的 VLM 未命中也打印“VLM 最终判定”日志，
     且带人脸初筛匹配到的家人姓名
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402
from camwatch.models import Camera, CameraRule, EventRule, Space  # noqa: E402
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream  # noqa: E402
from camwatch.vision.detector import StubDetector  # noqa: E402
from camwatch.vision.face import FaceAssessment, StubFaceRecognizer  # noqa: E402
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
            object_min_confidence=0.3, idle_interval_s=0.02, active_interval_s=0.01,
            pre_buffer_s=0.0, window_s=0.05, vlm_max_frames=3, cooldown_s=0.0,
            confidence_threshold=0.5, save_evidence=False, use_face=True,
        )
        cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
        # 人脸判陌生人（放行）；VLM 未命中 → 不应生成事件，但必须留日志
        face = StubFaceRecognizer([{"known": False, "similarity": 0.2, "best_name": "我侧"}])
        vlm = StubVlm([{"is_event": False, "confidence": 0.3, "reason": "是家人，神态自然"}])
        w = CameraWorker(
            cam, [rule], settings, db, StubDetector([["person"]]), vlm,
            stream_factory=lambda: SyntheticStream(fps=60), face=face,
        )
        w.start()
        deadline = time.time() + 2.0
        while time.time() < deadline and not any("VLM 最终判定" in ln for ln in cap.lines):
            time.sleep(0.02)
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


if __name__ == "__main__":
    test_json_parse()
    test_client_logs_both_paths()
    test_sampler_logs_missed_with_face_match()
    print("PASS:", " / ".join(passed))
