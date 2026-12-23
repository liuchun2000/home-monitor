"""人脸数据模型与公开协议（FaceAssessment / FaceRecognizer）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

# 保持拆分前 logger 名不变：按 logger 名挂 handler 的调用方依赖它。
logger = logging.getLogger("camwatch.vision.face")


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
