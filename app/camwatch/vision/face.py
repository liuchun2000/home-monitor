"""人脸比对：陌生人判定的确定性初筛。

为什么不让 VLM 判"是不是陌生人"：
  VLM 只能就着当前几帧说"这个人看起来不像家庭成员"。它没有记忆、
  换个角度就换结论，也没法回答"这是不是上周来过的阿姨"。
  能跨天稳定的只有人脸向量比对：
    家人先入库 → 每次检出 person 就比对人脸 → 最高相似度低于阈值才算陌生人。

实现选 insightface(buffalo_l) + onnxruntime：
  检测 + 5 点对齐 + 512 维 embedding，归一化后余弦相似度即可，
  不需要训练、不需要联网，家人照片放目录里就行。

家人库布局（CAMWATCH_FACE_DIR，默认 data/known_faces）：
  data/known_faces/爸爸/*.jpg
  data/known_faces/妈妈/*.jpg
  data/known_faces/奶奶/*.jpg
  一个姓名 = 一个子目录；同一人多张照片会取平均，比单张稳。

阈值（CAMWATCH_FACE_THRESHOLD，默认 0.45）：
  buffalo_l 的 cosine 相似度经验值——同人同场景 0.6~0.9，同人不同角度 0.4~0.7，
  不同人通常 <0.3。0.45 是"宁可放过也不误报"的保守取法，
  如果家人经常被认成陌生人，调低；如果陌生人被认成家人，调高。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

_IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


@dataclass
class FaceAssessment:
    """一次人脸比对的结果（针对画面里"最像家人"的那张脸）。"""

    known: bool = False                # 是否匹配到家人
    unknown: bool = False              # 是否**确认**为陌生人（检出人脸 + 家人库非空 + 低于阈值）
    best_name: str = ""                # 最相似的家人姓名
    similarity: float = 0.0            # 最高余弦相似度
    faces: int = 0                     # 检出的人脸数量
    reason: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    roi: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "known": self.known,
            "unknown": self.unknown,
            "best_name": self.best_name,
            "similarity": round(self.similarity, 3),
            "faces": self.faces,
            "reason": self.reason,
        }
        if self.roi is not None:
            out["roi"] = self.roi
        return out


@runtime_checkable
class FaceRecognizer(Protocol):
    def recognize(self, frame: Any, boxes: Any = None) -> FaceAssessment:
        ...


class InsightFaceRecognizer:
    """insightface 封装：懒加载 + 家人库内存索引 + 可热更新。"""

    def __init__(
        self,
        known_dir: str = "data/known_faces",
        threshold: float = 0.45,
        model_name: str = "buffalo_l",
        det_size: int = 640,
        min_face_px: int = 48,
        det_threshold: float = 0.5,
        *,
        use_roi: bool = True,
        roi_pad: float = 1.2,
        roi_min_gain_ratio: float = 0.5,
        roi_min_side: int = 256,
    ) -> None:
        self.known_dir = Path(known_dir)
        self.threshold = threshold
        self.model_name = model_name
        self.det_size = det_size
        self.min_face_px = min_face_px
        self.det_threshold = det_threshold
        self.use_roi = use_roi
        self.roi_pad = roi_pad
        self.roi_min_gain_ratio = roi_min_gain_ratio
        self.roi_min_side = roi_min_side
        self._app: Any = None
        self._lock = threading.Lock()
        self._gallery: dict[str, Any] = {}      # name -> 平均后的 embedding
        self._counts: dict[str, int] = {}
        self._load_error = ""
        self.reload_gallery()

    # ---------------------------------------------------------------- model
    def _ensure_app(self) -> Any:
        if self._app is not None:
            return self._app
        with self._lock:
            if self._app is None:
                try:
                    from insightface.app import FaceAnalysis  # 延迟导入
                except ImportError as exc:
                    self._load_error = f"未安装 insightface: {exc}"
                    raise RuntimeError(self._load_error) from exc
                app = FaceAnalysis(name=self.model_name, providers=["CPUExecutionProvider"])
                app.prepare(ctx_id=0, det_size=(self.det_size, self.det_size))
                self._app = app
            return self._app

    # ---------------------------------------------------------------- gallery
    def reload_gallery(self) -> dict[str, int]:
        """扫描家人目录，重建 embedding 索引。返回 {姓名: 照片数}。"""
        self.known_dir.mkdir(parents=True, exist_ok=True)
        try:
            import cv2
        except ImportError:  # pragma: no cover
            logger.warning("未安装 opencv，跳过家人库加载")
            return {}

        gallery: dict[str, Any] = {}
        counts: dict[str, int] = {}
        try:
            app = self._ensure_app()
            import numpy as np
        except Exception as exc:  # noqa: BLE001
            logger.warning("家人库未加载（模型不可用）: %s", exc)
            return {}

        for person_dir in sorted(p for p in self.known_dir.iterdir() if p.is_dir()):
            embs = []
            for img_path in sorted(person_dir.iterdir()):
                if img_path.suffix.lower() not in _IMG_EXT:
                    continue
                img = cv2.imread(str(img_path))
                if img is None:
                    continue
                try:
                    faces = app.get(img)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("人脸提取失败 %s: %s", img_path, exc)
                    continue
                if not faces:
                    logger.warning("照片里没检出人脸，已跳过: %s", img_path)
                    continue
                best = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
                embs.append(np.asarray(best.normed_embedding, dtype="float32"))
            if embs:
                mean = np.mean(np.stack(embs), axis=0)
                norm = float(np.linalg.norm(mean)) or 1.0
                gallery[person_dir.name] = mean / norm
                counts[person_dir.name] = len(embs)

        with self._lock:
            self._gallery = gallery
            self._counts = counts
        logger.info("家人库已加载: %s", counts or "空")
        return counts

    def list_people(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def add_person(self, name: str, image: Any, save: bool = True) -> bool:
        """把一张已读入的 BGR 图加进家人库；成功返回 True。

        图像来自 HTTP 上传时 save=True，会原样存到 data/known_faces/<name>/ 下，
        这样重启后还能从目录重建索引。
        """
        name = (name or "").strip()
        if not name or image is None:
            return False
        try:
            import cv2
            import numpy as np

            app = self._ensure_app()
            faces = app.get(image)
        except Exception as exc:  # noqa: BLE001
            logger.warning("加入家人库失败（模型不可用）: %s", exc)
            return False
        if not faces:
            return False
        best = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
        emb = np.asarray(best.normed_embedding, dtype="float32")

        with self._lock:
            old = self._gallery.get(name)
            if old is None:
                mean = emb
                self._counts[name] = 1
            else:
                n = self._counts.get(name, 1)
                mean = (old * n + emb) / (n + 1)
                self._counts[name] = n + 1
            norm = float(np.linalg.norm(mean)) or 1.0
            self._gallery[name] = mean / norm

        if save:
            folder = self.known_dir / name
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{len(list(folder.iterdir())) + 1}.jpg"
            try:
                cv2.imwrite(str(path), image)
            except Exception as exc:  # noqa: BLE001
                logger.warning("家人照片保存失败: %s", exc)
        return True

    # ---------------------------------------------------------------- recognize
    def recognize(self, frame: Any, boxes: Any = None) -> FaceAssessment:
        # P1-4：人框很小时先裁 ROI 并放大再检测，让远处人脸像素变大、达到 min_face_px。
        # 放大倍数记下来，min_face_px 与最终 bbox 都按放大后的图处理，
        # bbox 再映射回原帧（仅证据展示用，比对只用 embedding）。
        roi_info: dict[str, Any] | None = None
        scale = 1.0
        offset = (0, 0)
        infer_frame = frame
        if self.use_roi and boxes:
            from .roi import prepare_roi

            prep = prepare_roi(
                frame, boxes, pad=self.roi_pad,
                min_gain_ratio=self.roi_min_gain_ratio, min_side=self.roi_min_side,
            )
            if prep is not None:
                infer_frame, offset, scale, roi_info = prep

        try:
            import numpy as np

            app = self._ensure_app()
            faces = app.get(infer_frame)
        except Exception as exc:  # noqa: BLE001
            return FaceAssessment(reason=f"人脸检测失败: {exc}")

        if not faces:
            return FaceAssessment(faces=0, reason="未检出人脸")

        # 过滤太小/太模糊的脸，避免远处路人也参与比对
        usable = []
        for f in faces:
            x1, y1, x2, y2 = (float(v) for v in f.bbox)
            side = min(x2 - x1, y2 - y1)
            score = float(getattr(f, "det_score", 1.0))
            if side >= self.min_face_px and score >= self.det_threshold:
                usable.append((f, (x1, y1, x2, y2)))
        if not usable:
            return FaceAssessment(faces=len(faces), reason="人脸过小或不够清晰，跳过比对")

        with self._lock:
            gallery = dict(self._gallery)

        best_name, best_sim, best_bbox = "", -1.0, usable[0][1]
        for face, bbox in usable:
            emb = np.asarray(face.normed_embedding, dtype="float32")
            for name, ref in gallery.items():
                sim = float(np.dot(emb, ref))
                if sim > best_sim:
                    best_name, best_sim, best_bbox = name, sim, bbox

        if roi_info is not None:
            from .roi import map_box_scaled

            best_bbox = map_box_scaled(best_bbox, offset, scale)

        if not gallery:
            return FaceAssessment(
                known=False,
                similarity=0.0,
                faces=len(usable),
                reason="家人库为空，无法确认身份",
                bbox=best_bbox,
                roi=roi_info,
            )

        known = best_sim >= self.threshold
        return FaceAssessment(
            known=known,
            unknown=bool(gallery) and not known,
            best_name=best_name if known else "",
            similarity=max(0.0, best_sim),
            faces=len(usable),
            reason=(
                f"匹配家人 {best_name}（sim={best_sim:.2f}）"
                if known
                else f"最高相似度 {best_sim:.2f} < 阈值 {self.threshold:.2f}，判为陌生人"
            ),
            bbox=best_bbox,
            roi=roi_info,
        )


class StubFaceRecognizer:
    """按脚本返回比对结果，用于无模型自测与演示模式。"""

    def __init__(self, script: list[Any] | None = None, threshold: float = 0.45) -> None:
        # 默认"检出人脸且不认识"：演示模式下陌生人规则能直接跑通
        self.script = script if script is not None else [{"known": False, "similarity": 0.18}]
        self.threshold = threshold
        self.calls = 0

    def recognize(self, frame: Any, boxes: Any = None) -> FaceAssessment:
        self.calls += 1
        if not self.script:
            return FaceAssessment(faces=0, reason="stub 未配置")
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, FaceAssessment):
            return item
        data = dict(item or {})
        known = bool(data.get("known", False))
        sim = float(data.get("similarity", 0.85 if known else 0.18))
        faces = int(data.get("faces", 1))
        return FaceAssessment(
            known=known,
            unknown=bool(data.get("unknown", (not known) and faces > 0)),
            best_name=str(data.get("best_name", "家人" if known else "")),
            similarity=sim,
            faces=faces,
            reason=str(data.get("reason", "stub")),
        )


def list_known_people(known_dir: str | Path) -> dict[str, int]:
    """不加载模型，仅统计家人库目录（供界面展示）。"""
    root = Path(known_dir)
    if not root.exists():
        return {}
    out: dict[str, int] = {}
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        n = sum(1 for f in d.iterdir() if f.suffix.lower() in _IMG_EXT)
        if n:
            out[d.name] = n
    return out
