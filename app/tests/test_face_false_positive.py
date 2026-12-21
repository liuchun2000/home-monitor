"""陌生人事件"证据截图无人"误报修复回归自测。

运行：cd app && .venv/bin/python tests/test_face_false_positive.py

背景（现场 2026-12-20）：stranger 规则报了 5 条事件，证据图里全是客厅杂物、没有人。
根因链：face_independent=1 让画面无人时也全图跑 insightface → 它在杂物纹理上误检出
8px 的假脸 → roi_face_boost 放大 6 倍到 48px 通过 min_face_px=32 → 相似度仅 0.01~0.04
被当"明确陌生人" → face_authoritative=1 不调 VLM 直接告警 → 证据截图就是这张空画面。

本测试覆盖两处修复：
  A 相似度地板：与家人库相似度极低的脸按"非人脸纹理误检"丢弃，不判陌生人。
  B min_face_px 三级覆盖：全局→规则→摄像头逐级以更精确者为准（可放宽可收紧），未设置用全局。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.vision.face import InsightFaceRecognizer  # noqa: E402

passed: list[str] = []


class _FakeFace:
    def __init__(self, emb, bbox=(0.0, 0.0, 40.0, 40.0), det_score=0.9):
        self.normed_embedding = np.asarray(emb, dtype="float32")
        self.bbox = np.asarray(bbox, dtype="float32")
        self.det_score = det_score


class _FakeFaceApp:
    """每次 get 返回给定的人脸列表（用闭包支持多张脸/不同尺度）。"""

    def __init__(self, faces):
        self.faces = faces
        self.calls = 0

    def get(self, img, **kwargs):
        self.calls += 1
        f = self.faces
        return f(self.calls - 1, img) if callable(f) else list(f)


def _recognizer(faces, *, min_face_px=32, min_similarity=0.10, gallery=None, boost=False):
    """构造一个不加载真实模型、用假 app 的识别器，家人库默认 1 人。"""
    r = object.__new__(InsightFaceRecognizer)
    r.threshold = 0.45
    r.min_face_px = min_face_px
    r.det_threshold = 0.5
    r.min_similarity = min_similarity
    r.use_roi = False
    r.roi_face_boost = boost
    r.roi_face_boost_min_side = 192
    r.roi_face_boost_max_scale = 6.0
    r.roi_face_boost_trigger_px = 40
    r._lock = threading.Lock()
    r._load_error = ""
    if gallery is None:
        # 家人 "A" 的均值向量：单位向量 [1,0,0]
        gallery = {"A": {"mean": np.array([1.0, 0.0, 0.0], dtype="float32"),
                         "photos": []}}
    r._gallery = gallery
    r._app = _FakeFaceApp(faces)
    r._ensure_app = lambda: r._app
    return r


def test_low_similarity_texture_dropped():
    """A1：相似度 0.02 的纹理误检脸被地板过滤 → faces=0，不判陌生人。"""
    # 与家人均值 [1,0,0] 几乎正交的向量：cos≈0.02
    texture = np.array([0.02, 0.9998, 0.0], dtype="float32")
    # 原帧 8px 假脸，二次放大后达到 40px：仍应被相似度地板拦截。
    r = _recognizer(
        lambda call, img: [_FakeFace(texture, bbox=(0, 0, 8, 8))]
        if call == 0 else [_FakeFace(texture, bbox=(0, 0, 40, 40))],
        min_face_px=16, min_similarity=0.10, boost=True,
    )
    fa = r.recognize(np.zeros((64, 64, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 0, f"误检脸应被地板过滤，faces 应为 0，实际 {fa.faces}"
    assert fa.per_face == [], f"误检脸不应进入 per_face: {fa.per_face}"
    assert not fa.unknown, "误检脸不应被判为陌生人"
    assert "误检" in fa.reason, f"reason 应点明误检: {fa.reason}"
    passed.append("A1 相似度地板：极低相似度纹理误检脸被丢弃，不判陌生人")


def test_real_stranger_survives_floor():
    """A2：真实陌生人 sim=0.25（>地板 0.10、<阈值 0.45）仍正常判陌生人。"""
    stranger = np.array([0.25, 0.9682, 0.0], dtype="float32")
    r = _recognizer([_FakeFace(stranger)], min_similarity=0.10)
    fa = r.recognize(np.zeros((64, 64, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 1, f"真实陌生人脸应保留: {fa.reason}"
    assert len(fa.per_face) == 1 and fa.per_face[0]["known"] is False
    assert fa.unknown is True, "真实陌生人应判 unknown"
    assert abs(fa.similarity - 0.25) < 1e-2, fa.similarity
    passed.append("A2 相似度地板：真实陌生人(0.25)不受影响，仍判陌生人")


def test_floor_zero_disabled():
    """A3：min_similarity=0 关闭地板时，低相似度脸回到旧行为（被判陌生人）。"""
    texture = np.array([0.02, 0.9998, 0.0], dtype="float32")
    r = _recognizer([_FakeFace(texture)], min_similarity=0.0)
    fa = r.recognize(np.zeros((64, 64, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 1 and fa.unknown is True, "地板=0 应回退旧行为"
    passed.append("A3 min_similarity=0 关闭地板，回退旧行为")


def test_mixed_faces_only_stranger_kept():
    """A4：同框一张放大后才达标的误检脸(0.02)+一张原帧陌生人(0.25)，只保留后者。"""
    texture = np.array([0.02, 0.9998, 0.0], dtype="float32")
    stranger = np.array([0.25, 0.9682, 0.0], dtype="float32")
    r = _recognizer(
        lambda call, img: [
            _FakeFace(texture, bbox=(0, 0, 8, 8)),
            _FakeFace(stranger, bbox=(50, 0, 90, 40)),
        ] if call == 0 else [_FakeFace(texture, bbox=(0, 0, 40, 40))],
        min_face_px=16, min_similarity=0.10, boost=True,
    )
    fa = r.recognize(np.zeros((96, 96, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 1, f"应只保留 1 张可信脸: {fa.faces}"
    assert len(fa.per_face) == 1 and abs(fa.per_face[0]["similarity"] - 0.25) < 1e-2
    passed.append("A4 混合场景：放大的误检脸被剔除、原帧陌生人保留")


def test_direct_low_similarity_stranger_kept():
    """A5：原帧尺寸达标、检测置信度足够的真实陌生人，即使 sim<0.10 也保留。"""
    stranger = np.array([0.05, 0.9987, 0.0], dtype="float32")
    r = _recognizer([_FakeFace(stranger, bbox=(0, 0, 42, 42), det_score=0.825)],
                    min_similarity=0.10)
    fa = r.recognize(np.zeros((64, 64, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 1 and fa.unknown is True, fa.reason
    assert abs(fa.similarity - 0.05) < 1e-2
    passed.append("A5 原帧达标脸：低相似度真实陌生人不再被误丢弃")


def test_boost_failure_keeps_original_face():
    """A6：原图脸已达标但二次放大失败时，回退保留原图检测结果。"""
    stranger = np.array([0.25, 0.9682, 0.0], dtype="float32")
    r = _recognizer(
        lambda call, img: [_FakeFace(stranger, bbox=(0, 0, 30, 30))]
        if call == 0 else [],
        min_face_px=16, boost=True,
    )
    fa = r.recognize(np.zeros((64, 64, 3), dtype="uint8"), threshold=0.45)
    assert fa.faces == 1 and fa.unknown is True, fa.reason
    passed.append("A6 二次放大失败：回退保留原图达标人脸")


def test_min_face_px_override_is_hierarchical():
    """B1：全局→规则→摄像头逐级覆盖，以更精确层级为准（可放宽可收紧），未设置用全局。"""
    # 用一张短边 20px 的小脸（bbox 短边 20）
    face = _FakeFace(np.array([1.0, 0.0, 0.0], dtype="float32"), bbox=(0, 0, 20, 20))
    frame = np.zeros((64, 64, 3), dtype="uint8")

    # 覆盖=16（更精确，放宽）→ 以 16 为准，20px 脸可用（旧实现取 max 会拉回 32，正是要修的点）
    r1 = _recognizer([face], min_face_px=32)
    fa1 = r1.recognize(frame, threshold=0.45, min_face_px=16)
    assert fa1.faces == 1, f"覆盖 16 应以其为准，20px 脸可用: {fa1.reason}"

    # 覆盖=64（更精确，收紧）→ 以 64 为准 → 20px 脸被跳过
    r2 = _recognizer([face], min_face_px=32)
    fa2 = r2.recognize(frame, threshold=0.45, min_face_px=64)
    assert fa2.faces == 0, "覆盖 64 应以其为准，20px 脸被跳过"

    # 未设置（None）→ 用全局 16 → 20px 脸可用
    r3 = _recognizer([face], min_face_px=16)
    fa3_no = r3.recognize(frame, threshold=0.45)
    assert fa3_no.faces == 1, f"未覆盖时用全局 16，20px 脸应可用: {fa3_no.reason}"

    # 全局=16，覆盖=32（更精确，收紧）→ 以 32 为准 → 20px 脸被跳过
    r4 = _recognizer([face], min_face_px=16)
    fa4 = r4.recognize(frame, threshold=0.45, min_face_px=32)
    assert fa4.faces == 0, "覆盖 32 应以其为准（而非全局 16），20px 脸被跳过"
    passed.append("B1 最小像素逐级覆盖：更精确层级为准（可放宽可收紧）+ 未设置用全局")


def test_rule_model_accepts_face_min_px():
    """B2：EventRule 接受 face_min_px 覆盖字段，None/合法值均可。"""
    from camwatch.models import EventRule
    r = EventRule(name="stranger", use_face=True)
    assert r.face_min_px is None, "默认 None=用全局"
    r2 = EventRule(name="stranger", use_face=True, face_min_px=64)
    assert r2.face_min_px == 64
    passed.append("B2 EventRule 接受 face_min_px 覆盖字段")


if __name__ == "__main__":
    test_low_similarity_texture_dropped()
    test_real_stranger_survives_floor()
    test_floor_zero_disabled()
    test_mixed_faces_only_stranger_kept()
    test_direct_low_similarity_stranger_kept()
    test_boost_failure_keeps_original_face()
    test_min_face_px_override_is_hierarchical()
    test_rule_model_accepts_face_min_px()
    print("PASS:", " / ".join(passed))
