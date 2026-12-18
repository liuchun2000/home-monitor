"""阶段1：_identity_gate 与门控对接的自测（轻量 worker 桩，不加载 YOLO/insightface）。

运行：
    cd app && .venv/bin/python tests/test_identity_gate.py

覆盖点：
  1. track_enabled=0 → _identity_gate 恒返回 None（一键回退，走原逐帧逻辑）
  2. 家人轨迹建锚后，同 track 帧 → 返回 known 决策（继承）
  3. 不确定带帧不喂 identity（返回 None，落回原门控，避免锁定成陌生人）
  4. 无 track_id 的 hits（detect() 路径）→ 返回 None（回退）
  5. _face_gate 无脸 + 已有陌生人锚 → 放行（stranger）；无锚 → 跳过（不误报）
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from camwatch.pipeline.sampler import CameraWorker, RuleRuntime  # noqa: E402
from camwatch.models import EventRule  # noqa: E402
from camwatch.vision.detector import Detection  # noqa: E402
from camwatch.vision.face import FaceAssessment  # noqa: E402
from camwatch.vision.identity import IdentityTracker  # noqa: E402

passed: list[str] = []


def make_worker(*, track_enabled: bool, face_present: bool = True) -> CameraWorker:
    """用 __new__ 造最小 worker 桩，只设 _identity_gate 需要的字段。"""
    w = CameraWorker.__new__(CameraWorker)
    w.track_enabled = track_enabled
    w.face = object() if face_present else None
    w.camera = types.SimpleNamespace(id="cam1", name="客厅")
    w.settings = types.SimpleNamespace(face_unknown_band=0.24)
    w.identity = IdentityTracker(min_px=96, min_det=0.6, top_k=2, max_age_s=10)
    return w


def make_rt() -> RuleRuntime:
    return RuleRuntime(EventRule(name="陌生人", face_threshold=0.45))


def fa(per_face: list[dict], embeddings: list | None = None) -> FaceAssessment:
    return FaceAssessment(
        faces=len(per_face), per_face=per_face, gallery_size=3,
        embeddings=embeddings or [],
    )


def pf(bbox, sim, known, name="") -> dict:
    return {"bbox": bbox, "similarity": sim, "known": known,
            "best_name": name, "face_px": 150.0, "det_score": 0.9}


# ---------------------------------------------------------------- 1. 开关回退
def test_disabled_falls_back() -> None:
    w = make_worker(track_enabled=False)
    hits = [Detection("person", 0.9, (0, 0, 100, 200), 1)]
    result = w._identity_gate(make_rt(), 0.0, fa([pf((20, 40, 80, 100), 0.8, True, "爸爸")]), hits)
    assert result is None, result
    passed.append("track_enabled=0 → _identity_gate 恒 None（回退逐帧）")


# ---------------------------------------------------------------- 2. 家人建锚后继承
def test_family_inherit() -> None:
    w = make_worker(track_enabled=True)
    rt = make_rt()
    hits = [Detection("person", 0.9, (0, 0, 100, 200), 1)]
    e = np.zeros(8, dtype="float32"); e[0] = 1.0
    # 2 帧高质量家人 → 建锚
    for i, ts in enumerate([0.0, 0.3]):
        d = w._identity_gate(rt, ts, fa([pf((20, 40, 80, 100), 0.8, True, "爸爸")], [e]), hits)
        if i < 1:
            assert d is None, d
        else:
            assert d is not None and d.kind == "known" and d.label == "爸爸", d
    # 第 3 帧低质量（虽 face_px 低，但这里的 per_face 是门控给的；模拟继承路径）
    d3 = w._identity_gate(rt, 0.6, fa([pf((20, 40, 80, 100), 0.5, False, "")], [e]), hits)
    assert d3 is None, "不确定带 sim=0.5>=ceiling 应被跳过，不喂 identity"
    passed.append("家人建锚后同 track 帧返回 known；不确定带帧跳过")


# ---------------------------------------------------------------- 3. 不确定带不建锚
def test_uncertain_not_anchored() -> None:
    w = make_worker(track_enabled=True)
    hits = [Detection("person", 0.9, (0, 0, 100, 200), 3)]
    # sim=0.35 落在 [0.21, 0.45) 不确定带，连喂 5 帧都不该建锚
    for i in range(5):
        d = w._identity_gate(make_rt(), i * 0.3, fa([pf((20, 40, 80, 100), 0.35, False, "妈妈")]), hits)
        assert d is None, d
    assert w.identity.stats()["anchors"] == 0
    passed.append("不确定带帧不建锚（防把本人远景锁成陌生人）")


# ---------------------------------------------------------------- 4. 无 track_id 回退
def test_no_track_id_fallback() -> None:
    w = make_worker(track_enabled=True)
    hits = [Detection("person", 0.9, (0, 0, 100, 200))]  # track_id=-1
    d = w._identity_gate(make_rt(), 0.0, fa([pf((20, 40, 80, 100), 0.1, False)]), hits)
    assert d is None, d
    passed.append("无 track_id（detect 路径）→ 返回 None 回退")


# ---------------------------------------------------------------- 5. 无脸帧继承/跳过
def test_noface_inherit_or_skip() -> None:
    w = make_worker(track_enabled=True)
    rt = make_rt()
    hits = [Detection("person", 0.9, (0, 0, 100, 200), 9)]
    empty_fa = fa([])
    # 无锚：_identity_gate 返回 None（_face_gate 会走"未检出人脸跳过"）
    assert w._identity_gate(rt, 0.0, empty_fa, hits) is None
    # 先建陌生人锚
    e = np.zeros(8, dtype="float32"); e[1] = 1.0
    for ts in [0.0, 0.3]:
        w._identity_gate(rt, ts, fa([pf((20, 40, 80, 100), 0.1, False)], [e]), hits)
    # 无脸帧命中已有陌生人锚 → 返回 stranger
    d = w._identity_gate(rt, 0.6, empty_fa, hits)
    assert d is not None and d.kind == "stranger", d
    passed.append("无脸帧：无锚跳过 / 有陌生人锚继承放行")


def main() -> int:
    test_disabled_falls_back()
    test_family_inherit()
    test_uncertain_not_anchored()
    test_no_track_id_fallback()
    test_noface_inherit_or_skip()
    print("PASS:", " / ".join(passed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
