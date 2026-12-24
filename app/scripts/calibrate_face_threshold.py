"""人脸阈值现场标定工具（只读，不改配置、不改家人库）。

为什么需要：家人库每人只录 1 张注册照时，远景/侧脸的余弦相似度会大幅下降
（现场实测本人 sim=0.30，而默认阈值 0.45，直接被判成陌生人）。凭感觉调阈值
没有依据，这里用"同人 vs 异人"的相似度分布给出可解释的建议。

用法（在 app/ 目录下）：
    .venv/bin/python scripts/calibrate_face_threshold.py
    .venv/bin/python scripts/calibrate_face_threshold.py \
        --face-dir data/known_faces --evidence-dir data/evidence

输出五组数据：
  1) 同人：同一姓名目录下注册照两两相似度（应偏高）
  2) 异人：不同姓名注册照两两相似度（应偏低）
  3) 现场：证据图与家人库每张注册照的最高相似度（暴露"本人被判陌生人"的样本）
  4) 注册照人脸质量：每张注册照的人脸短边(face_px)与检测分(det_score)分布
  5) 证据图人脸质量：每张证据图检出人脸的 face_px / det_score 分布
     —— 供「锚点式跨帧身份跟踪」标定建锚门槛（ANCHOR_MIN_PX / ANCHOR_MIN_DET）。
并给出建议 face_threshold / face_unknown_band，以及"每人至少 3~5 张不同角度照片"的提示。

组 4/5 是阶段 0.2 新增：只读统计，不改配置、不改阈值建议逻辑。
"""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.vision.face import _IMG_EXT, InsightFaceRecognizer  # noqa: E402


def _face_px(face: Any) -> float:
    """人脸框短边像素。"""
    try:
        x1, y1, x2, y2 = (float(v) for v in face.bbox)
        return float(min(x2 - x1, y2 - y1))
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _embeddings(app: Any, folder: Path, recursive: bool = False) -> list[tuple[str, Path, np.ndarray]]:
    """返回 (name, path, emb) 三元组；需要质量统计时用 _embeddings_quality。"""
    return [item[:3] for item in _embeddings_quality(app, folder, recursive)]


def _embeddings_quality(
    app: Any, folder: Path, recursive: bool = False
) -> list[tuple[str, Path, np.ndarray, float, float]]:
    """返回 (name, path, emb, face_px, det_score)，供质量分布统计。"""
    out: list[tuple[str, Path, np.ndarray, float, float]] = []
    files = folder.rglob("*") if recursive else folder.glob("*")
    for path in sorted(files):
        if not path.is_file() or path.suffix.lower() not in _IMG_EXT:
            continue
        import cv2

        img = cv2.imread(str(path))
        if img is None:
            continue
        try:
            faces = app.get(img)
        except Exception:  # noqa: BLE001 - 单张坏图不影响标定
            continue
        if not faces:
            continue
        best = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
        out.append((
            path.parent.name if recursive else folder.name,
            path,
            np.asarray(best.normed_embedding, dtype="float32"),
            _face_px(best),
            float(getattr(best, "det_score", 0.0)),
        ))
    return out


def _pct(values: list[float], p: float) -> float:
    return float(np.percentile(values, p)) if values else 0.0


def _print_quality(title: str, rows: list[tuple[str, Path, np.ndarray, float, float]]) -> None:
    """打印一组人脸质量分布（face_px / det_score）。"""
    px = [r[3] for r in rows]
    det = [r[4] for r in rows]
    print(f"\n{title}")
    if not rows:
        print("    无可用人脸")
        return
    print(f"    n={len(rows)}  脸短边 px: min={min(px):.0f} p5={_pct(px,5):.0f} "
          f"median={_pct(px,50):.0f} max={max(px):.0f}")
    print(f"    检测分 det:   min={min(det):.3f} p5={_pct(det,5):.3f} "
          f"median={_pct(det,50):.3f} max={max(det):.3f}")
    for name, path, _emb, p, d in rows[:8]:
        print(f"    {name:8s} px={p:5.0f} det={d:.3f}  {path.name}")


def main() -> int:
    ap = argparse.ArgumentParser(description="人脸阈值现场标定")
    ap.add_argument("--face-dir", default="data/known_faces")
    ap.add_argument("--evidence-dir", default="data/evidence")
    ap.add_argument("--model", default="buffalo_l")
    args = ap.parse_args()

    face_dir = Path(args.face_dir)
    rec = InsightFaceRecognizer(str(face_dir), model_name=args.model)
    try:
        app = rec._ensure_app()
    except Exception as exc:  # noqa: BLE001
        print(f"无法加载 insightface 模型: {exc}")
        return 1

    gallery: list[tuple[str, Path, np.ndarray]] = []
    for person in sorted(p for p in face_dir.iterdir() if p.is_dir()):
        gallery.extend(_embeddings(app, person))
    if not gallery:
        print(f"家人库 {face_dir} 里没有检出人脸，先录入正脸清晰的照片。")
        return 1

    names = sorted({g[0] for g in gallery})
    print(f"家人库: {len(gallery)} 张可用注册照，{len(names)} 人：{', '.join(names)}")
    for name in names:
        n = sum(1 for g in gallery if g[0] == name)
        flag = "  ← 照片偏少，建议补到 3~5 张（正脸/侧脸/远景/低头）" if n < 3 else ""
        print(f"  {name}: {n} 张{flag}")

    intra = [
        float(np.dot(a[2], b[2]))
        for a, b in itertools.combinations(gallery, 2) if a[0] == b[0]
    ]
    inter = [
        float(np.dot(a[2], b[2]))
        for a, b in itertools.combinations(gallery, 2) if a[0] != b[0]
    ]
    print("\n[1] 同人注册照两两相似度（intra）")
    print(f"    n={len(intra)}  min={_pct(intra,0):.3f}  p5={_pct(intra,5):.3f}  "
          f"median={_pct(intra,50):.3f}  max={_pct(intra,100):.3f}")
    print("[2] 异人注册照两两相似度（inter）")
    print(f"    n={len(inter)}  min={_pct(inter,0):.3f}  p95={_pct(inter,95):.3f}  "
          f"max={_pct(inter,100):.3f}")

    # [4] 注册照人脸质量分布（阶段 0.2）：建锚门槛的主要依据。
    # 注册照在 <face_dir>/<姓名>/ 子目录里，逐目录取（recursive=False 只扫单层）。
    gallery_quality: list[tuple[str, Path, np.ndarray, float, float]] = []
    for person in sorted(p for p in face_dir.iterdir() if p.is_dir()):
        gallery_quality.extend(_embeddings_quality(app, person, recursive=False))
    _print_quality("[4] 家人库注册照人脸质量（face_px / det_score）", gallery_quality)

    ev_dir = Path(args.evidence_dir)
    scene: list[tuple[str, str, float]] = []
    evidence_quality: list[tuple[str, Path, np.ndarray, float, float]] = []
    if ev_dir.exists():
        evidence_quality = _embeddings_quality(app, ev_dir, recursive=True)
        for name, path, emb, _px, _det in evidence_quality:
            sims = [float(np.dot(emb, g[2])) for g in gallery]
            if sims:
                i = int(np.argmax(sims))
                scene.append((str(path), gallery[i][0], sims[i]))
    # [5] 证据图人脸质量分布（阶段 0.2）：现场远景脸到底有多小。
    _print_quality("[5] 现场证据图人脸质量（face_px / det_score）", evidence_quality)
    _anchor_px = [r[3] for r in evidence_quality]
    if _anchor_px:
        _qualifiable = [p for p in _anchor_px if p >= 96]
        print(f"    证据图达 96px 建锚门槛的比例: {len(_qualifiable)}/{len(_anchor_px)} "
              f"—— 比例越低，越说明远景帧本身难建锚，需靠跨帧跟踪补齐")
    if scene:
        vals = [x[2] for x in scene]
        print("\n[3] 现场证据图 vs 家人库（每张证据图取最像家人）")
        print(f"    n={len(vals)}  min={min(vals):.3f}  p5={_pct(vals,5):.3f}  "
              f"median={_pct(vals,50):.3f}  max={max(vals):.3f}")
        for path, name, sim in sorted(scene, key=lambda x: x[2])[:6]:
            print(f"    最低: sim={sim:.3f} 最像 {name}  {path}")
    else:
        print("\n[3] 现场证据图：无（--evidence-dir 下没检出人脸）")

    # 建议：阈值取"异人上界"与"同人下界"之间的中点；两者重叠时明确告警。
    inter_hi = _pct(inter, 95) if inter else 0.30
    intra_lo = _pct(intra, 5) if intra else 0.45
    scene_lo = min((x[2] for x in scene), default=None)
    inter_median = _pct(inter, 50)
    polluted = inter_median > 0.60  # 不同"姓名"之间这么像，基本是同一人的多角度照
    if polluted:
        print("\n⚠ 不同姓名目录之间相似度中位数高达 %.3f —— 极可能是把同一个人的"
              "多角度照片放进了不同姓名目录（现场 5 个目录就是这样）。" % inter_median)
        print("  请先把它们合并成 <一个姓名目录>/多张照片，再重新标定；"
              "当前 inter/intra 分布不能用来推阈值。")
    if intra_lo <= inter_hi and not polluted:
        print("\n⚠ 同人/异人分布重叠：单靠阈值无法兼顾，优先补多角度注册照，"
              "或用跨帧投票 + 不确定带兜底。")
    current = 0.45
    if polluted or not intra:
        print(f"\n建议 face_threshold 先保持 {current:.2f}，把重心放在补注册照与"
              "不确定带/跨帧投票上（当前数据不足以推新阈值）。")
        target = current
    else:
        target = max(0.20, min(0.60, (inter_hi + intra_lo) / 2.0))
        print(f"\n建议 face_threshold ≈ {target:.2f}（inter p95={inter_hi:.3f}, "
              f"intra p5={intra_lo:.3f}）")
    if scene_lo is not None:
        band = max(0.0, min(0.30, target - scene_lo + 0.02))
        print(f"现场最低相似度 {scene_lo:.3f}；若它是家人，建议 face_unknown_band ≈ "
              f"{band:.2f}（阈值 {target:.2f} - 该值 {scene_lo:.3f}），"
              f"把它落进不确定带而不是直接判陌生人。")
        print(f"  对应不确定带下界 {target - band:.3f}；现场样本 {scene_lo:.3f} "
              f"{'≤' if scene_lo < target - band else '>'} 下界，"
              f"{'会' if scene_lo < target - band else '不会'}被直接判陌生人。")
    print("配置位置：app/.env 的 CAMWATCH_FACE_THRESHOLD / CAMWATCH_FACE_UNKNOWN_BAND；"
          "改完重启服务生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
