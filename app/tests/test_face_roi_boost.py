"""人脸二次增强放大（roi_face_boost）自测。

运行：
    cd app && .venv/bin/python tests/test_face_roi_boost.py
依赖：numpy（insightface 不加载，用 fake app 注入）

覆盖点：
  1. 新增配置项默认值 + 阈值可配
  2. boost 开启：远景小脸（短边 < min_face_px）经二次放大后达到门槛 → 参与比对
  3. boost 关闭：同样的小脸被跳过（回退旧行为），且不触发二次检测
  4. 二次放大后 bbox 能映射回原帧坐标
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from camwatch.config import Settings  # noqa: E402
from camwatch.vision.face import InsightFaceRecognizer  # noqa: E402

passed: list[str] = []


class _FakeFace:
    def __init__(self, bbox, score, emb):
        self.bbox = bbox
        self.det_score = score
        self.normed_embedding = emb


class _FakeApp:
    """第一次在原图检出小脸（短边 30），第二次在放大 ROI 上检出大脸（短边 60）。"""

    def __init__(self, emb):
        self.emb = emb
        self.calls = 0
        self.last_shape = None

    def get(self, frame):
        self.calls += 1
        self.last_shape = frame.shape[:2]
        if self.calls == 1:
            return [_FakeFace((300, 150, 330, 180), 0.9, self.emb)]
        return [_FakeFace((10, 10, 70, 70), 0.9, self.emb)]


def _make_rec(*, boost: bool, min_face_px: int = 48) -> tuple[InsightFaceRecognizer, _FakeApp]:
    emb = np.ones(512, dtype="float32") / np.sqrt(512)
    tmp = tempfile.mkdtemp(prefix="camwatch-boost-")
    # 绕过构造时的 reload_gallery（否则会真的加载 insightface 模型）
    with patch.object(InsightFaceRecognizer, "reload_gallery", lambda self: {}):
        rec = InsightFaceRecognizer(
            known_dir=tmp, threshold=0.45, min_face_px=min_face_px,
            det_threshold=0.5, use_roi=False,
            roi_face_boost=boost, roi_face_boost_min_side=192,
            roi_face_boost_max_scale=6.0, roi_face_boost_trigger_px=96,
        )
    app = _FakeApp(emb)
    rec._app = app
    rec._gallery = {"爸爸": emb}
    rec._counts = {"爸爸": 1}
    return rec, app


def test_config_defaults():
    s = Settings()
    assert s.roi_face_boost is True, "二次增强放大默认应开启"
    assert s.face_det_threshold == 0.5
    assert s.roi_min_side == 256
    assert s.roi_max_scale == 4.0
    assert s.roi_face_boost_min_side == 192
    assert s.roi_face_boost_max_scale == 6.0
    assert s.roi_face_boost_trigger_px == 96
    passed.append("新配置默认值（开关默认开、阈值可配）")


def test_boost_lifts_small_face():
    rec, app = _make_rec(boost=True, min_face_px=48)
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    fa = rec.recognize(frame, boxes=None)
    assert app.calls == 2, f"应触发二次检测（原图 + 放大 ROI），实际 {app.calls} 次"
    assert fa.faces >= 1, "二次放大后的大脸应进入比对"
    assert fa.known is True, "embedding 命中家人库，应判为家人"
    assert "跳过" not in fa.reason
    # 第二次输入是被放大的 ROI（尺寸远小于原图但被放大过），验证确实走了放大分支
    assert app.last_shape is not None
    passed.append("boost 开启：远景小脸二次放大后达到门槛并命中家人")


def test_boost_off_skips():
    rec, app = _make_rec(boost=False, min_face_px=48)
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    fa = rec.recognize(frame, boxes=None)
    assert app.calls == 1, f"关闭后不应触发二次检测，实际 {app.calls} 次"
    assert not fa.known, "小脸不应进入比对"
    assert "人脸过小" in fa.reason and "跳过比对" in fa.reason, fa.reason
    passed.append("boost 关闭：小脸被跳过，回退旧行为（无二次检测）")


def test_boost_bbox_maps_back():
    rec, app = _make_rec(boost=True, min_face_px=48)
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    fa = rec.recognize(frame, boxes=None)
    x1, y1, x2, y2 = fa.bbox
    # 小脸原框约 (300,150)-(330,180)，紧裁外扩后应落在该邻域，且仍在原帧范围内
    assert 250 < x1 < 340 and 110 < y1 < 200, f"bbox 映射回原帧失败: {fa.bbox}"
    assert 0 <= x2 <= 640 and 0 <= y2 <= 360, fa.bbox
    passed.append("二次放大后 bbox 正确映射回原帧坐标")


if __name__ == "__main__":
    test_config_defaults()
    test_boost_lifts_small_face()
    test_boost_off_skips()
    test_boost_bbox_maps_back()
    print("PASS:", " / ".join(passed))
