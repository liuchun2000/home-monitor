"""StubFaceRecognizer：按脚本返回比对结果的无模型测试桩。"""

from __future__ import annotations

from typing import Any

from .models import FaceAssessment


class StubFaceRecognizer:
    """按脚本返回比对结果，用于无模型自测与演示模式。"""

    def __init__(self, script: list[Any] | None = None, threshold: float = 0.45) -> None:
        # 默认"检出人脸且不认识"：演示模式下陌生人规则能直接跑通
        self.script = script if script is not None else [{"known": False, "similarity": 0.18}]
        self.threshold = threshold
        self.calls = 0

    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
        self.calls += 1
        if not self.script:
            return FaceAssessment(faces=0, reason="stub 未配置")
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, FaceAssessment):
            return item
        thr = float(self.threshold if threshold is None else threshold)
        data = dict(item or {})
        sim = float(data.get("similarity", 0.85 if data.get("known") else 0.18))
        faces = int(data.get("faces", 1))
        gallery_size = int(data.get("gallery_size", 1))
        # 支持 per_faces 脚本项，用来构造"家人 + 陌生人同框"的回归场景
        raw_per = data.get("per_faces")
        if raw_per is None:
            raw_per = [
                {"similarity": sim, "best_name": str(data.get("best_name", "家人")), "known": sim >= thr}
            ] * max(1, faces) if faces else []
        per_face: list[dict[str, Any]] = []
        for p in raw_per:
            p = dict(p)
            s = float(p.get("similarity", sim))
            p["similarity"] = round(s, 3)
            # D4：known 一律按传入阈值重算，与识别器行为一致
            p["known"] = bool(gallery_size) and s >= thr
            p.setdefault("best_name", "家人" if p["known"] else "")
            per_face.append(p)
        # 不确定带参考照：脚本可给 reference_photos=[{name,similarity,path}, ...]，
        # 按 reference_top_k 截断返回（默认 []，保持既有测试行为不变）。
        refs: list[dict[str, Any]] = []
        if reference_top_k > 0:
            raw_refs = data.get("reference_photos") or []
            refs = [dict(r) for r in raw_refs[:reference_top_k]]
        known = bool(gallery_size) and sim >= thr
        # 阶段1：脚本可选 face_px/det_score/boosted，透传给聚合层供建锚测试用；
        # 默认值 0/0/False 与旧脚本完全一致（既有测试不受影响）。
        return FaceAssessment(
            known=known,
            unknown=bool(gallery_size) and faces > 0 and any(not p["known"] for p in per_face),
            best_name=str(data.get("best_name", "家人" if known else "")),
            similarity=sim,
            faces=faces,
            reason=str(data.get("reason", "stub")),
            per_face=per_face,
            reference_photos=refs,
            gallery_size=gallery_size,
            face_px=float(data.get("face_px", 0.0) or 0.0),
            det_score=float(data.get("det_score", 0.0) or 0.0),
            boosted=bool(data.get("boosted", False)),
            embeddings=list(data.get("embeddings") or []),
        )
