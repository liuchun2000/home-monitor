"""InsightFaceRecognizer：insightface 封装（懒加载 + 家人库内存索引 + ROI/二次放大）。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gallery import _IMG_EXT, _top_reference_photos, valid_face_name
from .models import FaceAssessment, logger
from .skimage_compat import _patch_skimage_similarity_estimate

_UsableFace = tuple[
    Any,
    tuple[float, float, float, float],
    list[tuple[tuple[int, int], float]],
    dict[str, Any],
]


def _face_side(face: Any) -> float:
    x1, y1, x2, y2 = (float(v) for v in face.bbox)
    return min(x2 - x1, y2 - y1)


def _face_score(face: Any) -> float:
    return float(getattr(face, "det_score", 1.0))


def _face_quality(face: Any, boosted: bool) -> dict[str, Any]:
    return {"face_px": _face_side(face), "det_score": _face_score(face), "boosted": boosted}


def _map_bbox(
    bbox: tuple[float, float, float, float],
    transforms: list[tuple[tuple[int, int], float]],
) -> tuple[float, float, float, float]:
    from ..roi import map_box_scaled

    mapped = bbox
    for off, sc in transforms:
        mapped = map_box_scaled(mapped, off, sc)
    return mapped


@dataclass
class _MatchResult:
    """逐张脸比对与最佳脸选择的中间聚合。

    保存逐脸明细、向量、bbox 坐标变换链与被相似度地板过滤的分值，
    供构造 FaceAssessment 以及跨帧身份建锚使用。
    """

    per_face: list[dict[str, Any]] = field(default_factory=list)
    embeddings: list[Any] = field(default_factory=list)
    best_name: str = ""
    best_sim: float = -1.0
    best_emb: Any = None
    best_bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    best_transforms: list[tuple[tuple[int, int], float]] = field(default_factory=list)
    best_quality: dict[str, Any] = field(default_factory=lambda: {"face_px": 0.0, "det_score": 0.0, "boosted": False})
    low_sim_dropped: list[float] = field(default_factory=list)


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
        min_similarity: float = 0.10,
        *,
        use_roi: bool = True,
        roi_pad: float = 1.2,
        roi_min_gain_ratio: float = 0.5,
        roi_min_side: int = 256,
        roi_max_scale: float = 4.0,
        roi_face_boost: bool = True,
        roi_face_boost_min_side: int = 192,
        roi_face_boost_max_scale: float = 6.0,
        roi_face_boost_trigger_px: int = 96,
    ) -> None:
        # 仅在真正使用 insightface 时打 skimage 补丁，避免导入 camwatch.plugins 门面产生全局副作用
        _patch_skimage_similarity_estimate()
        self.known_dir = Path(known_dir)
        self.threshold = threshold
        self.model_name = model_name
        self.det_size = det_size
        self.min_face_px = min_face_px
        self.det_threshold = det_threshold
        self.min_similarity = float(min_similarity)
        self.use_roi = use_roi
        self.roi_pad = roi_pad
        self.roi_min_gain_ratio = roi_min_gain_ratio
        self.roi_min_side = roi_min_side
        self.roi_max_scale = roi_max_scale
        self.roi_face_boost = roi_face_boost
        self.roi_face_boost_min_side = roi_face_boost_min_side
        self.roi_face_boost_max_scale = roi_face_boost_max_scale
        self.roi_face_boost_trigger_px = roi_face_boost_trigger_px
        self._app: Any = None
        self._lock = threading.Lock()
        # name -> {"mean": 平均 embedding, "photos": [{"path","emb","det_score"}, ...]}
        # mean 用于身份判定/阈值比较（稳定）；photos 保留逐张向量，供不确定带取 top1-2 参考照。
        self._gallery: dict[str, dict[str, Any]] = {}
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
            photos: list[dict[str, Any]] = []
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
                # 一张照片可能检出多张脸，取检测置信度最高的那张作为该照片的特征。
                best = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
                emb = np.asarray(best.normed_embedding, dtype="float32")
                embs.append(emb)
                photos.append({
                    "path": str(img_path), "emb": emb,
                    "det_score": float(getattr(best, "det_score", 0.0)),
                })
            # 同一人的多张照片取 embedding 均值再归一化，作为该人的单一比对锚点；
            # 没有任何可用照片的目录不进 gallery，避免空向量参与相似度计算。
            if embs:
                mean = np.mean(np.stack(embs), axis=0)
                norm = float(np.linalg.norm(mean)) or 1.0
                gallery[person_dir.name] = {"mean": mean / norm, "photos": photos}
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
        det_score = float(getattr(best, "det_score", 0.0))

        saved_path = ""
        with self._lock:
            # 文件编号与 gallery 更新放在同一把锁内，取"第一个未占用的序号"：
            # 并发/批量上传时若用 len(folder.iterdir())+1 取号会算出相同编号并互相覆盖；
            # 写盘失败时 saved_path="" 不记入 photos，保持索引与磁盘一致。
            if save:
                folder = self.known_dir / name
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    n = 1
                    while (folder / f"{n}.jpg").exists():
                        n += 1
                    path = folder / f"{n}.jpg"
                    if cv2.imwrite(str(path), image):
                        saved_path = str(path)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("家人照片保存失败: %s", exc)
            entry = self._gallery.get(name)
            if entry is None:
                mean = emb
                self._counts[name] = 1
                photos: list[dict[str, Any]] = []
            else:
                n = self._counts.get(name, 1)
                mean = (entry["mean"] * n + emb) / (n + 1)
                self._counts[name] = n + 1
                photos = list(entry.get("photos", []))
            norm = float(np.linalg.norm(mean)) or 1.0
            photos.append({"path": saved_path, "emb": emb, "det_score": det_score})
            self._gallery[name] = {"mean": mean / norm, "photos": photos}
        return True

    def rename_person(self, old_name: str, new_name: str) -> dict[str, int]:
        """给家人改名：同时改磁盘目录与内存索引。

        姓名同时是 known_dir 下的目录名和内存索引 key，两处必须一起改，
        否则下次 reload_gallery 会把改名结果还原。向量本身与姓名无关，直接搬 key 即可。

        失败时抛 ValueError（由接口层转 400），保证不会留下"目录改了、索引没改"的中间态。
        """
        old, new = (old_name or "").strip(), (new_name or "").strip()
        if not valid_face_name(old) or not valid_face_name(new):
            raise ValueError("姓名非法：不能为空、含 / 或 \\，或为 . / ..")
        if old == new:
            with self._lock:
                return dict(self._counts)

        with self._lock:
            old_dir = self.known_dir / old
            new_dir = self.known_dir / new
            if old not in self._counts and not old_dir.is_dir():
                raise ValueError(f"家人「{old}」不存在")
            if new in self._counts or new_dir.exists():
                raise ValueError(f"姓名「{new}」已被占用")
            try:
                old_dir.rename(new_dir)
            except OSError as exc:  # noqa: BLE001
                raise ValueError(f"改名失败（目录重命名错误）: {exc}") from exc
            if old in self._gallery:
                entry = self._gallery.pop(old)
                # 目录已改名，逐张照片的 path 要同步到新目录，否则不确定带参考照会读不到文件
                old_prefix = str(old_dir)
                for ph in entry.get("photos", []):
                    p = str(ph.get("path", ""))
                    if p.startswith(old_prefix):
                        ph["path"] = str(new_dir) + p[len(old_prefix):]
                self._gallery[new] = entry
            if old in self._counts:
                self._counts[new] = self._counts.pop(old)
            return dict(self._counts)

    def delete_person(self, name: str) -> dict[str, int]:
        """删除某位家人：删掉其照片目录并移除内存索引。

        姓名同时是 known_dir 下的目录名和内存索引 key，两处必须一起清掉，
        否则下次 reload_gallery 又会把这个人加载回来。
        """
        name = (name or "").strip()
        if not valid_face_name(name):
            raise ValueError("姓名非法：不能为空、含 / 或 \\，或为 . / ..")

        with self._lock:
            person_dir = self.known_dir / name
            if name not in self._counts and not person_dir.is_dir():
                raise ValueError(f"家人「{name}」不存在")
            # 先删磁盘目录，成功后再移除索引；索引移除失败时目录已删，重载也不会复活。
            if person_dir.is_dir():
                import shutil

                try:
                    shutil.rmtree(person_dir)
                except OSError as exc:  # noqa: BLE001
                    raise ValueError(f"删除照片目录失败: {exc}") from exc
            self._gallery.pop(name, None)
            self._counts.pop(name, None)
            return dict(self._counts)

    # ---------------------------------------------------------------- recognize
    def _prepare_infer_frame(
        self, frame: Any, boxes: Any
    ) -> tuple[Any, dict[str, Any] | None, tuple[int, int], float]:
        """按需裁 ROI 并放大，返回 (推理帧, roi_info, 偏移, 放大倍数)。"""
        roi_info: dict[str, Any] | None = None
        scale = 1.0
        offset = (0, 0)
        infer_frame = frame
        if self.use_roi and boxes:
            from ..roi import prepare_roi

            prep = prepare_roi(
                frame, boxes, pad=self.roi_pad,
                min_gain_ratio=self.roi_min_gain_ratio, min_side=self.roi_min_side,
                max_scale=self.roi_max_scale,
            )
            if prep is not None:
                infer_frame, offset, scale, roi_info = prep
        return infer_frame, roi_info, offset, scale

    def _collect_usable_faces(
        self,
        faces: list[Any],
        infer_frame: Any,
        app: Any,
        mpx: int,
        base_transforms: list[tuple[tuple[int, int], float]],
    ) -> tuple[list[_UsableFace], int, float]:
        """过滤小脸并做二次紧裁放大，返回 (可用脸列表, 尝试放大的脸数, 放大后最大短边)。"""
        # 每张可用脸带一条坐标映射链 [(offset, scale), ...]，按序调用 map_box_scaled
        # 可从"检测所在图"的坐标一路映射回原帧。第一层来自人框 ROI；二次放大再追加一层。
        usable: list[_UsableFace] = []
        for f in faces:
            if _face_side(f) >= mpx and _face_score(f) >= self.det_threshold:
                x1, y1, x2, y2 = (float(v) for v in f.bbox)
                usable.append((f, (x1, y1, x2, y2), list(base_transforms), _face_quality(f, False)))

        # 二次增强：对检出的小脸（含 < min_face_px 被上层丢掉的）紧裁 ROI 再放大检测，
        # 让远处人脸的像素达到 min_face_px。放大只发生在 ROI 内，不改送 VLM 的全幅窗口。
        boost_attempted = 0
        boost_after_side = 0.0
        boosted_usable: list[_UsableFace] = []
        boosted_source_ids: set[int] = set()
        if self.roi_face_boost:
            from ..roi import _resize, crop, expand_box

            small = sorted((f for f in faces if _face_side(f) < self.roi_face_boost_trigger_px),
                           key=_face_side, reverse=True)[:6]
            boost_attempted = len(small)
            for f in small:
                x1, y1, x2, y2 = (float(v) for v in f.bbox)
                face_side = max(1.0, _face_side(f))
                tight = expand_box((x1, y1, x2, y2), infer_frame.shape, pad=1.8)
                sub, off2 = crop(infer_frame, tight)
                sc2 = max(1.0, min(self.roi_face_boost_max_scale,
                                   float(self.roi_face_boost_min_side) / face_side))
                sub = _resize(sub, sc2)
                try:
                    faces2 = app.get(sub)
                except Exception as exc:  # noqa: BLE001 - 单张脸放大失败不影响其它脸
                    logger.warning("二次放大后检测失败，跳过该脸: %s", exc)
                    continue
                for f2 in faces2:
                    boost_after_side = max(boost_after_side, _face_side(f2))
                    if _face_side(f2) >= mpx and _face_score(f2) >= self.det_threshold:
                        a, b, c, d = (float(v) for v in f2.bbox)
                        boosted_usable.append((f2, (a, b, c, d),
                                               [(off2, sc2)] + list(base_transforms), _face_quality(f2, True)))
                        boosted_source_ids.add(id(f))
            # 逐脸回退：只有放大成功且有效的脸才替换原图结果，避免二次放大失败时
            # 把已达标的 32~96px 正脸静默丢弃。
            if boosted_source_ids:
                usable = [item for item in usable if id(item[0]) not in boosted_source_ids]
                usable.extend(boosted_usable)
        return usable, boost_attempted, boost_after_side

    def _match_faces(
        self, usable: list[_UsableFace], gallery: dict[str, Any], mpx: int, thr: float, np: Any
    ) -> _MatchResult:
        """逐张脸与家人库比对并汇总最优脸；被相似度地板过滤的脸只记入 low_sim_dropped。"""
        # 逐张脸比对，per_face 保留每张脸的相似度/最相似家人/是否家人。
        # 聚合字段仍取"最像家人"的那张，保持 FaceAssessment 既有语义。
        result = _MatchResult(
            best_bbox=usable[0][1],
            best_transforms=usable[0][2],
            best_quality=usable[0][3],
        )
        # 相似度地板过滤"疑似非人脸纹理"：insightface 对杂物/花纹也会挤出一张脸
        # 和 embedding，这种向量与家人库几乎正交（实测 0.01~0.04）；若只按
        # "低于阈值即陌生人"判定，这类误检会被当成最强证据。
        for face, bbox, transforms, quality in usable:
            emb = np.asarray(face.normed_embedding, dtype="float32")
            face_name, face_sim = "", -1.0
            for name, ref in gallery.items():
                mean = ref["mean"] if isinstance(ref, dict) else ref
                sim = float(np.dot(emb, mean))
                if sim > face_sim:
                    face_name, face_sim = name, sim
            # 地板只拦截"原帧本来就很小、靠放大才达到比对尺寸"的脸。真实陌生人
            # 与家人库余弦相似度也可能 <0.10，不能仅凭低相似度判为非人脸，
            # 否则正脸陌生人会在门控被静默丢弃。
            # 原帧尺寸按 bbox 映射链计算，不能用放大后的检测图尺寸，否则 8px 纹理
            # 放大到 48px 后会绕过保护，重新造成"证据图无人却报陌生人"。
            mapped_for_quality = _map_bbox(bbox, transforms)
            original_side = min(
                mapped_for_quality[2] - mapped_for_quality[0],
                mapped_for_quality[3] - mapped_for_quality[1],
            )
            # 地板仅在家人库非空时有意义：库空走下面的 gallery_size=0 分支，
            # 那时 face_sim 恒为 -1，不能拿地板把它误伤成"无脸"。
            # getattr 兜底：测试桩或 object.__new__ 构造的实例可能没有该属性。
            sim_floor = getattr(self, "min_similarity", 0.10)
            if (
                gallery and sim_floor > 0 and face_sim < sim_floor
                and original_side < mpx
            ):
                result.low_sim_dropped.append(max(0.0, face_sim))
                continue
            result.embeddings.append(emb)
            if face_sim > result.best_sim:
                result.best_name, result.best_sim = face_name, face_sim
                result.best_emb = emb
                result.best_bbox, result.best_transforms, result.best_quality = bbox, transforms, quality
            mapped = _map_bbox(bbox, transforms)
            result.per_face.append({
                "similarity": round(max(0.0, face_sim), 3),
                "best_name": face_name,
                "known": bool(gallery) and face_sim >= thr,
                "bbox": [round(float(v), 1) for v in mapped],
                # 逐脸质量（检测图尺度），供门控"逐脸建锚"用
                "face_px": round(float(quality["face_px"]), 1),
                "det_score": round(float(quality["det_score"]), 3),
                "boosted": bool(quality["boosted"]),
            })
        return result

    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
        # 识别器按门控传入的规则级 face_threshold 判 known，不自行改用全局阈值。
        thr = float(self.threshold if threshold is None else threshold)
        # 人脸短边下限逐级覆盖：全局 CAMWATCH_FACE_MIN_PX → 规则 face_min_px → 摄像头 overrides，
        # supervisor 已把摄像头 overrides 合并进规则对象，故非 None 直接采用，只有 None 才沿用全局值。
        mpx = int(self.min_face_px if min_face_px is None else int(min_face_px))
        # 家人库人数必须在所有返回分支前就确定：早期返回也要带 gallery_size，避免被门控误判成库为空。
        with self._lock:
            gallery = dict(self._gallery)
        gallery_size = len(gallery)
        # 人框很小时先裁 ROI 并放大再检测；放大倍数与偏移用于把 bbox 映射回原帧。
        infer_frame, roi_info, offset, scale = self._prepare_infer_frame(frame, boxes)

        try:
            import numpy as np

            app = self._ensure_app()
            faces = app.get(infer_frame)
        except Exception as exc:  # noqa: BLE001
            return FaceAssessment(reason=f"人脸检测失败: {exc}", gallery_size=gallery_size)

        if not faces:
            return FaceAssessment(faces=0, reason="未检出人脸", gallery_size=gallery_size)

        # usable 第 4 项为该脸在"检测所在图"上的质量，供建锚判定。
        base_transforms: list[tuple[tuple[int, int], float]] = []
        if roi_info is not None:
            base_transforms.append((offset, scale))
        usable, boost_attempted, boost_after_side = self._collect_usable_faces(
            faces, infer_frame, app, mpx, base_transforms
        )

        if not usable:
            max_side = max((_face_side(f) for f in faces), default=0.0)
            boost_note = (
                f"，已二次放大 {boost_attempted} 张（放大后最大短边 {boost_after_side:.0f}px）"
                if boost_attempted else ""
            )
            return FaceAssessment(
                faces=0,  # 无可信脸：门控见 0 走跳过分支；检出数仍写在 reason 里供诊断
                reason=(f"人脸过小或不够清晰，跳过比对（检出 {len(faces)} 张，"
                        f"最大短边 {max_side:.0f}px < {mpx}px "
                        f"或检测分 < {self.det_threshold}；ROI 放大 {scale:.1f}x"
                        f"{boost_note}）"),
                roi=roi_info,
                gallery_size=gallery_size,
            )

        matched = self._match_faces(usable, gallery, mpx, thr, np)

        # 全部检出脸都被相似度地板判为"疑似非人脸纹理误检"：按"无可信人脸"返回。
        if matched.low_sim_dropped and not matched.per_face:
            return FaceAssessment(
                faces=0,
                reason=(
                    f"检出 {len(matched.low_sim_dropped)} 张脸但相似度均低于可信下限 "
                    f"{getattr(self, 'min_similarity', 0.10):.2f}（最高 {max(matched.low_sim_dropped):.3f}），"
                    f"疑似非人脸纹理误检，跳过比对"
                ),
                roi=roi_info,
                gallery_size=gallery_size,
            )

        best_bbox = _map_bbox(matched.best_bbox, matched.best_transforms)
        # 聚合质量：face_px 取 best face 映射回原帧后的短边，det_score/boosted 取实际提 embedding 那张脸。
        best_face_px = min(best_bbox[2] - best_bbox[0], best_bbox[3] - best_bbox[1])

        if not gallery:
            return FaceAssessment(
                known=False,
                similarity=0.0,
                faces=len(usable),
                reason="家人库为空，无法确认身份",
                bbox=best_bbox,
                roi=roi_info,
                per_face=matched.per_face,
                gallery_size=0,
                face_px=best_face_px,
                det_score=float(matched.best_quality["det_score"]),
                boosted=bool(matched.best_quality["boosted"]),
                embeddings=matched.embeddings,
            )

        # 不确定带辅助：用"最像家人的那张脸"的向量，与家人库逐张原始 photo 向量比对，
        # 取全局 top-K（姓名/相似度/图片路径），供不确定带连同监控帧一起送 VLM 辅助比对。
        reference_photos = _top_reference_photos(matched.best_emb, gallery, reference_top_k)

        known = matched.best_sim >= thr
        strangers = [p for p in matched.per_face if not p["known"]]
        return FaceAssessment(
            known=known,
            unknown=bool(strangers),
            best_name=matched.best_name,
            similarity=max(0.0, matched.best_sim),
            faces=len(matched.per_face),  # 通过相似度地板的可信脸数（被判误检的不计入）
            reason=(
                f"最像家人的脸匹配 {matched.best_name}（sim={matched.best_sim:.2f}）"
                + (f"，另有 {len(strangers)} 张脸低于阈值 {thr:.2f}" if strangers else "")
                if known
                else f"最高相似度 {matched.best_sim:.2f} < 阈值 {thr:.2f}，判为陌生人"
            ),
            bbox=best_bbox,
            roi=roi_info,
            per_face=matched.per_face,
            reference_photos=reference_photos,
            gallery_size=len(gallery),
            face_px=best_face_px,
            det_score=float(matched.best_quality["det_score"]),
            boosted=bool(matched.best_quality["boosted"]),
            embeddings=matched.embeddings,
        )
