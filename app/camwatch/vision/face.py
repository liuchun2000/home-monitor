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

可比对门槛（原来硬编码，现均可配）：
  CAMWATCH_FACE_MIN_PX（48）        脸短边下限；监控远景脸常达不到，是被跳过的主因
  CAMWATCH_FACE_DET_THRESHOLD（0.5） 检测置信度下限
  CAMWATCH_ROI_MIN_SIDE（256）/ MAX_SCALE（4.0）  第一层人框 ROI 的放大目标

二次增强放大（CAMWATCH_ROI_FACE_BOOST，默认 1 开启）：
  远景小脸即便做过人框 ROI 仍可能 < min_face_px。开启后对检出的小脸再紧裁、
  放大到 BOOST_MIN_SIDE（192）后重新检测，让脸达到可比对比的像素。
  BOOST_TRIGGER_PX（96）：短边小于此值才触发二次放大，避免对清晰大脸无意义重采样。
  关掉开关即回退到"单次 ROI + 硬门槛过滤"的旧行为。

相似度地板（CAMWATCH_FACE_MIN_SIMILARITY，默认 0.10）：
  防止"极低相似度被当成铁证陌生人"。insightface 对非人脸纹理（杂物/花纹/背景）
  也会硬挤出一张脸和 embedding，这种向量与家人库几乎正交（实测 0.01~0.04），
  但门控原本只看"是否低于阈值"，越低越判陌生人 —— 于是画面无人的误检被当成
  最强证据直接告警。真实陌生人的余弦相似度也可能低于 0.10，不能一概丢弃。
  地板只用于"原帧尺寸不足 min_face_px、靠 ROI 放大才达到比对尺寸"的脸，拦截
  小纹理误检；原帧尺寸与检测置信度已达标的脸仍保留并参与身份判定。
  设 0 可关闭地板（旧行为）。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


def _patch_skimage_similarity_estimate() -> None:
    """从源头消除 insightface 触发的 skimage `estimate` 弃用警告。

    根因：insightface 的 face_align.estimate_norm() 调用
    ``skimage.transform.SimilarityTransform().estimate(src, dst)``，而 skimage
    0.26 起把实例方法 ``estimate`` 标记为弃用，改用类方法 ``from_estimate``。
    每次首次人脸比对都会往 stderr 打一条 FutureWarning，看起来像启动报错。

    这里不抑制警告、也不改第三方库文件（升级会被覆盖），而是把被弃用的
    ``estimate`` 实现替换为转调 ``from_estimate``——两者算出的 3x3 变换矩阵
    完全等价（实测差异 0.0），且新 API 不会触发弃用警告。所有调用方
    （包括 insightface 内部）自动受益。若未来 skimage 移除该方法则跳过补丁。
    """
    try:
        from skimage.transform import SimilarityTransform

        est_method = getattr(SimilarityTransform, "estimate", None)
        from_est = getattr(SimilarityTransform, "from_estimate", None)
        if est_method is None or from_est is None:
            return
        # 已打过补丁（幂等，避免 reload 重复包裹）
        if getattr(est_method, "_camwatch_patched", False):
            return

        def _estimate(self, src, dst, *args, **kwargs):
            est = SimilarityTransform.from_estimate(src, dst, *args, **kwargs)
            # from_estimate 返回 FailedEstimation 时布尔值为 False；成功时把
            # 参数写回原实例，保持旧 estimate 的副作用语义（self.params 被更新）。
            if est:
                self.params = est.params
            return bool(est)

        _estimate._camwatch_patched = True  # type: ignore[attr-defined]
        # 用 setattr 绕过 method-assign 检查：skimage 有类型标注，但 CI 未安装时退化为 Any，
        # 直接赋值会让 type: ignore 在两种环境下一边失效（unused-ignore）一边必需。
        setattr(SimilarityTransform, "estimate", _estimate)
    except Exception as exc:  # noqa: BLE001 - 补丁失败不应阻止人脸功能
        logger.debug("skimage SimilarityTransform.estimate 补丁跳过: %s", exc)


_patch_skimage_similarity_estimate()

_IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def valid_face_name(name: Any) -> bool:
    """姓名能否作为家人库子目录名：非空、单层、非 . / ..、不含分隔符。"""
    if not isinstance(name, str):
        return False
    n = name.strip()
    return bool(n) and n not in (".", "..") and "/" not in n and "\\" not in n and Path(n).name == n


def _top_reference_photos(best_emb: Any, gallery: dict, top_k: int) -> list[dict[str, Any]]:
    """用最像家人的向量与家人库每张原始照片比对，取全局 top-K。

    纯计算，从 InsightFaceRecognizer.recognize 提取；numpy 延迟导入以保持
    「无 insightface 环境仍可 import 本模块」的特性。
    """
    if top_k <= 0 or best_emb is None:
        return []
    import numpy as np

    scored: list[tuple[float, str, str]] = []
    for name, ref in gallery.items():
        photos = ref.get("photos", []) if isinstance(ref, dict) else []
        for ph in photos:
            pemb = ph.get("emb")
            if pemb is None:
                continue
            scored.append((float(np.dot(best_emb, pemb)), name, str(ph.get("path", ""))))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [
        {"name": n, "similarity": max(0.0, s), "path": p}
        for s, n, p in scored[:top_k]
    ]


@dataclass
class FaceAssessment:
    """一次人脸比对的结果。

    聚合字段（similarity/best_name/known）仍指"最像家人的那张脸"，
    D5 新增 per_face 记录**每一张**可用人脸的判断，供门控逐脸放行。
    """

    known: bool = False                # 最像家人的那张脸是否匹配到家人
    unknown: bool = False              # 是否存在**确认**为陌生人的脸（家人库非空 + 低于阈值）
    best_name: str = ""                # 最相似的家人姓名
    similarity: float = 0.0            # 最高余弦相似度
    faces: int = 0                     # 检出的人脸数量
    reason: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    roi: dict[str, Any] | None = None
    per_face: list[dict[str, Any]] = field(default_factory=list)
    gallery_size: int = 0              # 家人库人数；0 表示库空，门控按 face_empty_as_stranger 开关决定跳过/判陌生人
    # 不确定带辅助：与"最像家人的那张脸"相似度最高的 top-K 家人原始照片（含姓名/相似度/路径），
    # 供不确定带把参考照一起送 VLM 做外貌比对；仅在 recognize(reference_top_k>0) 时填充。
    reference_photos: list[dict[str, Any]] = field(default_factory=list)
    # 阶段1：最像家人那张脸的质量信号，供"高置信帧建锚"用。语义与 similarity/best_name 对齐
    # （都指同一张 best face）。face_px=短边像素（原帧尺度），det_score=检测置信度，
    # boosted=是否经过二次放大才达到可比像素。默认值保证既有构造/测试桩不受影响。
    face_px: float = 0.0
    det_score: float = 0.0
    boosted: bool = False
    # 阶段1：逐脸 embedding（512 维归一化向量），与 per_face 一一对应，供 identity 建锚/EMA。
    # 不落盘、不进 as_dict（向量太大且含隐私）；仅内存态给门控/身份跟踪用。
    embeddings: list[Any] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "known": self.known,
            "unknown": self.unknown,
            "best_name": self.best_name,
            "similarity": round(self.similarity, 3),
            "faces": self.faces,
            "reason": self.reason,
            "gallery_size": self.gallery_size,
        }
        # 质量信号仅在有值时落盘，避免给旧证据增加一堆 0 字段
        if self.face_px or self.det_score or self.boosted:
            out["quality"] = {
                "face_px": round(self.face_px, 1),
                "det_score": round(self.det_score, 3),
                "boosted": bool(self.boosted),
            }
        if self.per_face:
            out["per_face"] = self.per_face[:10]
        if self.reference_photos:
            # 只落盘可审计的元数据，不带图像本体
            out["reference_photos"] = [
                {"name": r.get("name", ""), "similarity": round(float(r.get("similarity", 0.0)), 3),
                 "path": r.get("path", "")}
                for r in self.reference_photos[:5]
            ]
        if self.roi is not None:
            out["roi"] = self.roi
        return out


@runtime_checkable
class FaceRecognizer(Protocol):
    """管道热路径的人脸识别契约（公开路径：``camwatch.plugins.FaceRecognizer``）。

    1.1 起签名写全（与 ``InsightFaceRecognizer`` 一致）：
      - ``threshold``：规则级/摄像头级覆盖阈值，None 用组件自身默认
      - ``reference_top_k``：不确定带需要返回的 top-K 家人参考照数量，0 不返回
      - ``min_face_px``：人脸短边下限覆盖值，None 用组件自身默认

    家人库管理（查询/录入/改名/删除/重建索引）是可选能力，见
    ``camwatch.plugins.FaceLibrary``；只实现本协议时管理接口返回 501。
    """

    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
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
                best = max(faces, key=lambda f: float(getattr(f, "det_score", 0.0)))
                emb = np.asarray(best.normed_embedding, dtype="float32")
                embs.append(emb)
                photos.append({
                    "path": str(img_path), "emb": emb,
                    "det_score": float(getattr(best, "det_score", 0.0)),
                })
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
            # 文件编号与 gallery 更新放在同一把锁内：旧实现在锁外用
            # len(folder.iterdir())+1 取号，并发/批量上传时两次调用会算出同一个
            # 编号并互相覆盖照片。这里取"第一个未占用的序号"，写盘失败也保持
            # 索引与磁盘一致（saved_path="" 时不往 photos 里记路径）。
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
    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
        # D4：门控把规则级 face_threshold 传进来，识别器不再自行用全局阈值判 known。
        thr = float(self.threshold if threshold is None else threshold)
        # 人脸短边下限三级覆盖：全局 CAMWATCH_FACE_MIN_PX → 规则 face_min_px → 摄像头 overrides，
        # 逐级以更精确的一层为准（摄像头覆盖规则、规则覆盖全局）。supervisor 已把摄像头
        # overrides 合并进规则对象，故这里收到的 min_face_px 已是"摄像头 > 规则"的最终值：
        # 非 None 直接采用（哪怕低于全局，让小像素机位能设低门槛、大像素机位设高门槛滤远景），
        # 只有 None（各级均未设置）才沿用全局值。
        mpx = int(self.min_face_px if min_face_px is None else int(min_face_px))
        # 家人库人数必须在所有返回分支前就确定：早期返回（检测失败/未检出人脸/
        # 人脸过小）过去没带 gallery_size，用了默认 0，被门控误判成"家人库为空"。
        with self._lock:
            gallery = dict(self._gallery)
        gallery_size = len(gallery)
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
                max_scale=self.roi_max_scale,
            )
            if prep is not None:
                infer_frame, offset, scale, roi_info = prep

        try:
            import numpy as np

            app = self._ensure_app()
            faces = app.get(infer_frame)
        except Exception as exc:  # noqa: BLE001
            return FaceAssessment(reason=f"人脸检测失败: {exc}", gallery_size=gallery_size)

        if not faces:
            return FaceAssessment(faces=0, reason="未检出人脸", gallery_size=gallery_size)

        # 每张可用脸带一条坐标映射链 [(offset, scale), ...]，按序调用 map_box_scaled
        # 可从"检测所在图"的坐标一路映射回原帧。第一层来自人框 ROI；二次放大再追加一层。
        # 阶段1：usable 第 4 项为该脸在"检测所在图"上的质量（短边/det_score/是否二次放大），
        # 供建锚判定；语义与 insightface 实际提 embedding 的那张脸一致。
        base_transforms: list[tuple[tuple[int, int], float]] = []
        if roi_info is not None:
            base_transforms.append((offset, scale))

        def _side(face: Any) -> float:
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            return min(x2 - x1, y2 - y1)

        def _score(face: Any) -> float:
            return float(getattr(face, "det_score", 1.0))

        def _quality(face: Any, boosted: bool) -> dict[str, Any]:
            return {"face_px": _side(face), "det_score": _score(face), "boosted": boosted}

        # 过滤太小/太模糊的脸，避免远处路人也参与比对。
        # 开启二次增强时，偏小（< trigger_px）的脸不在这一层用，交给下面的紧裁放大重新检测。
        usable: list[tuple[Any, tuple[float, float, float, float],
                           list[tuple[tuple[int, int], float]], dict[str, Any]]] = []
        for f in faces:
            if _side(f) >= mpx and _score(f) >= self.det_threshold:
                x1, y1, x2, y2 = (float(v) for v in f.bbox)
                usable.append((f, (x1, y1, x2, y2), list(base_transforms), _quality(f, False)))

        # 二次增强：对检出的小脸（含 < min_face_px 被上层丢掉的）紧裁 ROI 再放大检测，
        # 让远处人脸的像素达到 min_face_px。放大只发生在 ROI 内，不改送 VLM 的全幅窗口。
        boost_attempted = 0
        boost_after_side = 0.0
        boosted_usable: list[tuple[Any, tuple[float, float, float, float],
                                   list[tuple[tuple[int, int], float]], dict[str, Any]]] = []
        boosted_source_ids: set[int] = set()
        if self.roi_face_boost:
            from .roi import _resize, crop, expand_box

            small = sorted((f for f in faces if _side(f) < self.roi_face_boost_trigger_px),
                           key=_side, reverse=True)[:6]
            boost_attempted = len(small)
            for f in small:
                x1, y1, x2, y2 = (float(v) for v in f.bbox)
                face_side = max(1.0, _side(f))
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
                    boost_after_side = max(boost_after_side, _side(f2))
                    if _side(f2) >= mpx and _score(f2) >= self.det_threshold:
                        a, b, c, d = (float(v) for v in f2.bbox)
                        boosted_usable.append((f2, (a, b, c, d),
                                               [(off2, sc2)] + list(base_transforms), _quality(f2, True)))
                        boosted_source_ids.add(id(f))
            # 逐脸回退：哪张脸放大成功才替换哪张脸；放大失败/无有效脸时保留原图结果。
            # 否则原本已达标的 32~96px 正脸会被二次放大失败静默丢弃。
            if boosted_source_ids:
                usable = [item for item in usable if id(item[0]) not in boosted_source_ids]
                usable.extend(boosted_usable)

        if not usable:
            max_side = max((_side(f) for f in faces), default=0.0)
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

        def _map_bbox(
            bbox: tuple[float, float, float, float],
            transforms: list[tuple[tuple[int, int], float]],
        ) -> tuple[float, float, float, float]:
            from .roi import map_box_scaled

            mapped = bbox
            for off, sc in transforms:
                mapped = map_box_scaled(mapped, off, sc)
            return mapped

        # D5：逐张脸比对，per_face 保留每张脸的相似度/最相似家人/是否家人。
        # 聚合字段仍取"最像家人"的那张，保持 FaceAssessment 既有语义。
        per_face: list[dict[str, Any]] = []
        embeddings: list[Any] = []  # 阶段1：与 per_face 一一对应，供 identity 建锚/EMA
        best_name, best_sim = "", -1.0
        best_emb: Any = None
        best_bbox, best_transforms, best_quality = usable[0][1], usable[0][2], usable[0][3]
        # 相似度地板过滤掉的"疑似非人脸纹理"：insightface 对杂物/花纹也会硬挤出
        # 一张脸和 embedding，这种向量与家人库几乎正交（现场实测 0.01~0.04），
        # 门控原本只看"是否低于阈值"，越低越判陌生，于是画面无人的误检被当成铁证。
        low_sim_dropped: list[float] = []
        for face, bbox, transforms, quality in usable:
            emb = np.asarray(face.normed_embedding, dtype="float32")
            face_name, face_sim = "", -1.0
            for name, ref in gallery.items():
                mean = ref["mean"] if isinstance(ref, dict) else ref
                sim = float(np.dot(emb, mean))
                if sim > face_sim:
                    face_name, face_sim = name, sim
            # 地板只拦截"原帧本来就很小、靠放大才达到比对尺寸"的脸。真实陌生人
            # 与家人库余弦相似度也可能 <0.10，不能仅凭低相似度判为非人脸；否则
            # 正脸陌生人会在门控被静默丢弃（2026-12-20 推流视频复现）。
            # 原帧尺寸按 bbox 映射链计算，不能用放大后的检测图尺寸，否则 8px 纹理
            # 放大到 48px 后会绕过保护，重新造成"证据图无人却报陌生人"。
            mapped_for_quality = _map_bbox(bbox, transforms)
            original_side = min(
                mapped_for_quality[2] - mapped_for_quality[0],
                mapped_for_quality[3] - mapped_for_quality[1],
            )
            # 地板仅在家人库非空时有意义：库空走下面的 gallery_size=0 分支，
            # 那时 face_sim 恒为 -1，不能拿地板把它误伤成"无脸"。
            # getattr 兜底：测试桩/旧代码用 object.__new__ 构造时可能没有该属性。
            sim_floor = getattr(self, "min_similarity", 0.10)
            if (
                gallery and sim_floor > 0 and face_sim < sim_floor
                and original_side < mpx
            ):
                low_sim_dropped.append(max(0.0, face_sim))
                continue
            embeddings.append(emb)
            if face_sim > best_sim:
                best_name, best_sim = face_name, face_sim
                best_emb = emb
                best_bbox, best_transforms, best_quality = bbox, transforms, quality
            mapped = _map_bbox(bbox, transforms)
            per_face.append({
                "similarity": round(max(0.0, face_sim), 3),
                "best_name": face_name,
                "known": bool(gallery) and face_sim >= thr,
                "bbox": [round(float(v), 1) for v in mapped],
                # 阶段1：逐脸质量（检测图尺度），供门控"逐脸建锚"用
                "face_px": round(float(quality["face_px"]), 1),
                "det_score": round(float(quality["det_score"]), 3),
                "boosted": bool(quality["boosted"]),
            })

        # 全部检出脸都被相似度地板判为"疑似非人脸纹理误检"：按"无可信人脸"返回。
        # 门控见 faces=0 会走跳过分支，不再把极低相似度的误检当成铁证陌生人。
        if low_sim_dropped and not per_face:
            return FaceAssessment(
                faces=0,
                reason=(
                    f"检出 {len(low_sim_dropped)} 张脸但相似度均低于可信下限 "
                    f"{getattr(self, 'min_similarity', 0.10):.2f}（最高 {max(low_sim_dropped):.3f}），"
                    f"疑似非人脸纹理误检，跳过比对"
                ),
                roi=roi_info,
                gallery_size=gallery_size,
            )

        best_bbox = _map_bbox(best_bbox, best_transforms)
        # 聚合质量：face_px 取 best face 映射回原帧后的短边（与证据图/基线同一尺度），
        # det_score / boosted 取实际提 embedding 那张脸（best_quality）的检测信号。
        best_face_px = min(best_bbox[2] - best_bbox[0], best_bbox[3] - best_bbox[1])

        if not gallery:
            return FaceAssessment(
                known=False,
                similarity=0.0,
                faces=len(usable),
                reason="家人库为空，无法确认身份",
                bbox=best_bbox,
                roi=roi_info,
                per_face=per_face,
                gallery_size=0,
                face_px=best_face_px,
                det_score=float(best_quality["det_score"]),
                boosted=bool(best_quality["boosted"]),
                embeddings=embeddings,
            )

        # 不确定带辅助：用"最像家人的那张脸"的向量，与家人库逐张原始 photo 向量比对，
        # 取全局 top-K（姓名/相似度/图片路径），供不确定带连同监控帧一起送 VLM 辅助比对。
        reference_photos = _top_reference_photos(best_emb, gallery, reference_top_k)

        known = best_sim >= thr
        strangers = [p for p in per_face if not p["known"]]
        return FaceAssessment(
            known=known,
            unknown=bool(strangers),
            best_name=best_name,
            similarity=max(0.0, best_sim),
            faces=len(per_face),  # 通过相似度地板的可信脸数（被判误检的不计入）
            reason=(
                f"最像家人的脸匹配 {best_name}（sim={best_sim:.2f}）"
                + (f"，另有 {len(strangers)} 张脸低于阈值 {thr:.2f}" if strangers else "")
                if known
                else f"最高相似度 {best_sim:.2f} < 阈值 {thr:.2f}，判为陌生人"
            ),
            bbox=best_bbox,
            roi=roi_info,
            per_face=per_face,
            reference_photos=reference_photos,
            gallery_size=len(gallery),
            face_px=best_face_px,
            det_score=float(best_quality["det_score"]),
            boosted=bool(best_quality["boosted"]),
            embeddings=embeddings,
        )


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
