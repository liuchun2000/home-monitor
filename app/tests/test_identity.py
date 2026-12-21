"""阶段1：轨迹身份锚点（IdentityTracker）自测。

运行：
    cd app && .venv/bin/python tests/test_identity.py
依赖：numpy（无需 insightface / ultralytics）

覆盖点（对应方案 PERSON_RECOGNITION_PLAN §3 阶段1）：
  1. top_k 连续高质量帧才建锚（防首帧误锁）
  2. 已建锚后低质量帧继承身份（抗漂移核心）
  3. 按 (camera_id, track_id) 隔离：同框多人 / 跨摄像头不串号
  4. 宽限期保留 + 超时销毁
  5. 家人 + 已确认陌生人两类均可建锚
  6. EMA 平滑：高质量帧更新锚向量且不改变维度
  7. clear_camera 清理（摄像头断开防串号）
  8. 逐脸归属 _assign_face_to_person：脸中心落在 person 框内、取最小框
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from camwatch.vision.identity import (  # noqa: E402
    LABEL_FAMILY, LABEL_STRANGER, IdentityTracker,
)
from camwatch.pipeline.sampler import CameraWorker  # noqa: E402
from camwatch.vision.detector import Detection  # noqa: E402

passed: list[str] = []


def emb(seed: int) -> np.ndarray:
    v = np.zeros(8, dtype="float32")
    v[seed % 8] = 1.0
    return v


# ---------------------------------------------------------------- 1. top_k 建锚
def test_topk_build() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=3, max_age_s=10)
    d1 = t.observe("cam", 1, ts=0.0, label="爸爸", kind=LABEL_FAMILY, sim=0.7,
                   face_px=120, det_score=0.8, embedding=emb(0))
    assert not d1.decided and d1.source == "candidate", d1
    d2 = t.observe("cam", 1, ts=0.3, label="爸爸", kind=LABEL_FAMILY, sim=0.72,
                   face_px=130, det_score=0.82, embedding=emb(0))
    assert not d2.decided, d2
    d3 = t.observe("cam", 1, ts=0.6, label="爸爸", kind=LABEL_FAMILY, sim=0.75,
                   face_px=140, det_score=0.85, embedding=emb(0))
    assert d3.decided and d3.kind == "known" and d3.source == "anchor", d3
    assert d3.anchor is not None and d3.anchor.hits == 3
    passed.append("top_k 连续帧建锚（前2帧候选、第3帧建锚）")


# ---------------------------------------------------------------- 2. 低质量帧继承
def test_inherit_low_quality() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=2, max_age_s=10)
    for i, ts in enumerate([0.0, 0.3]):
        t.observe("cam", 5, ts=ts, label="陌生人", kind=LABEL_STRANGER, sim=0.1,
                  face_px=150, det_score=0.9, embedding=emb(1))
    # 低质量（背对小脸）帧：仍继承陌生人锚，不重新判
    d = t.observe("cam", 5, ts=0.6, label="妈妈", kind=LABEL_FAMILY, sim=0.8,
                  face_px=20, det_score=0.3, embedding=emb(2))
    assert d.decided and d.kind == "stranger" and d.source == "inherit", d
    assert d.label == "陌生人"
    passed.append("低质量帧继承已有锚身份（不被小脸/侧脸带偏）")


# ---------------------------------------------------------------- 3. 多人/跨摄像头隔离
def test_isolation() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=2, max_age_s=10)
    # 同框两人：track 1=家人，track 2=陌生人，各自建锚互不污染
    for tid, label, kind, seed in [(1, "爸爸", LABEL_FAMILY, 0), (2, "陌生人", LABEL_STRANGER, 1)]:
        for i, ts in enumerate([0.0, 0.3]):
            t.observe("cam", tid, ts=ts, label=label, kind=kind, sim=0.7,
                      face_px=150, det_score=0.9, embedding=emb(seed))
    a1 = t.resolve_anchor("cam", 1)
    a2 = t.resolve_anchor("cam", 2)
    assert a1 is not None and a1.label == "爸爸", a1
    assert a2 is not None and a2.label == "陌生人", a2
    # 另一摄像头同 track_id：不共享锚
    assert t.resolve_anchor("camB", 1) is None
    d = t.observe("camB", 1, ts=0.6, label="妈妈", kind=LABEL_FAMILY, sim=0.7,
                  face_px=150, det_score=0.9, embedding=emb(3))
    assert not d.decided, d
    passed.append("同框多人一人一锚 + 跨摄像头 track_id 隔离")


# ---------------------------------------------------------------- 4. 宽限期 + 超时
def test_grace_and_prune() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=1, max_age_s=3.0)
    t.observe("cam", 7, ts=0.0, label="爸爸", kind=LABEL_FAMILY, sim=0.7,
              face_px=150, det_score=0.9, embedding=emb(0))
    # 宽限期内 touch 续命，锚仍在
    t.touch("cam", 7, ts=2.0)
    assert t.resolve_anchor("cam", 7) is not None
    assert t.prune(ts=2.5) == 0
    # 超过 max_age_s 后销毁
    assert t.prune(ts=6.0) == 1
    assert t.resolve_anchor("cam", 7) is None
    passed.append("宽限期 touch 续命 + 超时 prune 销毁")


# ---------------------------------------------------------------- 5. 两类标签建锚
def test_both_label_kinds() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=1, max_age_s=10)
    df = t.observe("cam", 1, ts=0.0, label="奶奶", kind=LABEL_FAMILY, sim=0.8,
                   face_px=150, det_score=0.9, embedding=emb(0))
    ds = t.observe("cam", 2, ts=0.0, label="陌生人", kind=LABEL_STRANGER, sim=0.1,
                   face_px=150, det_score=0.9, embedding=emb(1))
    assert df.kind == "known" and df.decided, df
    assert ds.kind == "stranger" and ds.decided, ds
    passed.append("家人 + 已确认陌生人两类均可建锚")


# ---------------------------------------------------------------- 6. EMA 平滑
def test_ema() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=1, max_age_s=10, ema_alpha=0.5)
    d = t.observe("cam", 1, ts=0.0, label="爸爸", kind=LABEL_FAMILY, sim=0.7,
                  face_px=150, det_score=0.9, embedding=emb(0))
    a = d.anchor
    assert a is not None and a.embedding is not None
    v1 = a.embedding.copy()
    t.observe("cam", 1, ts=0.3, label="爸爸", kind=LABEL_FAMILY, sim=0.71,
              face_px=150, det_score=0.9, embedding=emb(1))
    assert a.embedding.shape == v1.shape
    assert not np.array_equal(a.embedding, v1), "EMA 应随新帧更新向量"
    norm = float(np.linalg.norm(a.embedding))
    assert abs(norm - 1.0) < 1e-5, norm
    passed.append("高质量帧 EMA 更新锚向量且保持归一化")


# ---------------------------------------------------------------- 7. clear_camera
def test_clear_camera() -> None:
    t = IdentityTracker(min_px=96, min_det=0.6, top_k=1, max_age_s=10)
    t.observe("cam", 1, ts=0.0, label="爸爸", kind=LABEL_FAMILY, sim=0.7,
              face_px=150, det_score=0.9)
    t.observe("camB", 1, ts=0.0, label="妈妈", kind=LABEL_FAMILY, sim=0.7,
              face_px=150, det_score=0.9)
    t.clear_camera("cam")
    assert t.resolve_anchor("cam", 1) is None
    assert t.resolve_anchor("camB", 1) is not None
    passed.append("clear_camera 只清指定摄像头，防重连串号")


# ---------------------------------------------------------------- 8. 逐脸归属
def test_assign_face_to_person() -> None:
    hits = [
        Detection("person", 0.9, (0, 0, 100, 200)),
        Detection("person", 0.9, (200, 0, 300, 200)),
    ]
    # 脸中心 (50,100) 落在第 0 个 person 框
    assert CameraWorker._assign_face_to_person((30, 80, 70, 120), hits) == 0
    # 脸中心 (250,100) 落在第 1 个
    assert CameraWorker._assign_face_to_person((230, 80, 270, 120), hits) == 1
    # 脸在框外
    assert CameraWorker._assign_face_to_person((500, 500, 520, 520), hits) == -1
    passed.append("逐脸归属：脸中心落在最小 person 框内")


def main() -> int:
    test_topk_build()
    test_inherit_low_quality()
    test_isolation()
    test_grace_and_prune()
    test_both_label_kinds()
    test_ema()
    test_clear_camera()
    test_assign_face_to_person()
    print("PASS:", " / ".join(passed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
