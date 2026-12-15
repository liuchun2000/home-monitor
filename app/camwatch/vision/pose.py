"""姿态估计：把"画面里有个人"变成"这个人是不是躺地上了"。

为什么不能只靠 YOLO 的 person：
  person 只回答"有人"。坐着、躺着看电视、弯腰捡东西、蹲下都有人，
  但只有"从直立变成横躺、并且起不来"才是摔倒。原先的实现是
  "命中 person 就加密采样送 VLM"，结果 VLM 每 5 秒被叫一次，误报和延迟都高。

这里加的一层是**几何**判断，不是又一个模型猜测：
  1) ultralytics 姿态模型给出 COCO-17 关键点 + person 框
  2) 三个和"倒地"强相关的量：
     - 躯干与竖直方向夹角（肩中点 → 髋中点），直立≈0°，横躺≈90°
     - person 框宽高比，躺倒时 w/h 明显大于 1
     - 髋部相对画面高度，倒地后髋部靠近画面下缘
  3) 加权得到 0~1 的 fall_score，超过阈值算"单帧疑似倒地"
  4) "持续倒地多久"这层跨帧判断放在采样器里（EventRule.pose_confirm_s），
     因为站着走过的瞬间、坐下的一刻都可能出现一两帧异常姿态。

只有几何确认倒地后，才切到加密采样并把时序窗口送 VLM 做最终复核 ——
VLM 负责回答"这是摔倒还是自己躺下休息"，姿态模型负责"值不值得问"。
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

try:  # 纯几何计算不需要 numpy，但关键点通常以 ndarray 传入
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]


# COCO-17 关键点索引（YOLOv8-pose 顺序）
NOSE = 0
L_SHOULDER, R_SHOULDER = 5, 6
L_HIP, R_HIP = 11, 12
L_KNEE, R_KNEE = 13, 14
L_ANKLE, R_ANKLE = 15, 16


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


@dataclass
class FallAssessment:
    """单帧姿态判断结果。"""

    score: float = 0.0                 # 0~1，越大越像倒地
    is_fall: bool = False
    angle_deg: float | None = None     # 躯干与竖直方向夹角，None 表示关键点不足以计算
    aspect: float = 0.0                # person 框 宽/高
    hip_rel: float = 0.0               # 髋部 y / 画面高度
    keypoints_ok: int = 0              # 有效关键点数量（置信度达标）
    reason: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    roi: dict[str, Any] | None = None  # P1-4：是否做了 ROI 裁剪及其参数

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "score": round(self.score, 3),
            "is_fall": self.is_fall,
            "angle_deg": None if self.angle_deg is None else round(self.angle_deg, 1),
            "aspect": round(self.aspect, 2),
            "hip_rel": round(self.hip_rel, 2),
            "keypoints_ok": self.keypoints_ok,
            "reason": self.reason,
        }
        if self.roi is not None:
            out["roi"] = self.roi
        return out


def _to_pairs(keypoints: Any) -> list[tuple[float, float, float]]:
    """把 (17,3) 的 ndarray / 嵌套列表统一成 [(x, y, conf), ...]。"""
    out: list[tuple[float, float, float]] = []
    for row in keypoints:
        try:
            x, y = float(row[0]), float(row[1])
            c = float(row[2]) if len(row) > 2 else 1.0
        except (TypeError, ValueError, IndexError):
            out.append((0.0, 0.0, 0.0))
            continue
        out.append((x, y, c))
    return out


def _midpoint(
    kpts: list[tuple[float, float, float]], a: int, b: int, min_conf: float
) -> tuple[float, float] | None:
    if a >= len(kpts) or b >= len(kpts):
        return None
    (xa, ya, ca), (xb, yb, cb) = kpts[a], kpts[b]
    if ca >= min_conf and cb >= min_conf:
        return ((xa + xb) / 2.0, (ya + yb) / 2.0)
    # 只一侧可见时用可见的那一侧，总比放弃好
    if ca >= min_conf:
        return (xa, ya)
    if cb >= min_conf:
        return (xb, yb)
    return None


def assess_pose(
    keypoints: Any,
    bbox: tuple[float, float, float, float],
    frame_shape: tuple[int, ...],
    *,
    threshold: float = 0.6,
    min_kpt_conf: float = 0.3,
) -> FallAssessment:
    """纯函数：由关键点 + person 框 + 画面尺寸算出倒地判断，便于单测。"""
    kpts = _to_pairs(keypoints)
    height = float(frame_shape[0]) if len(frame_shape) >= 1 else 0.0
    width = float(frame_shape[1]) if len(frame_shape) >= 2 else 0.0

    x1, y1, x2, y2 = bbox
    bw, bh = max(1e-6, x2 - x1), max(1e-6, y2 - y1)
    aspect = bw / bh

    shoulder = _midpoint(kpts, L_SHOULDER, R_SHOULDER, min_kpt_conf)
    hip = _midpoint(kpts, L_HIP, R_HIP, min_kpt_conf)

    angle_deg: float | None = None
    if shoulder and hip:
        vx, vy = hip[0] - shoulder[0], hip[1] - shoulder[1]
        if abs(vx) + abs(vy) > 1e-6:
            # 与竖直方向的夹角：直立≈0°，横躺≈90°
            angle_deg = math.degrees(math.atan2(abs(vx), abs(vy)))

    hip_rel = 0.0
    if hip and height > 0:
        hip_rel = _clamp(hip[1] / height)
    elif height > 0:
        hip_rel = _clamp(y2 / height)

    # 分项打分：夹角占主导，宽高比与髋部高度作为交叉验证
    parts: list[tuple[float, float]] = []
    if angle_deg is not None:
        parts.append((0.50, _clamp((angle_deg - 35.0) / 55.0)))
    parts.append((0.30, _clamp((aspect - 0.75) / 0.75)))
    parts.append((0.20, _clamp((hip_rel - 0.45) / 0.35)))

    total_w = sum(w for w, _ in parts) or 1.0
    score = sum(w * s for w, s in parts) / total_w

    np_ok = sum(1 for _, _, c in kpts if c >= min_kpt_conf)
    is_fall = score >= threshold

    bits = [f"score={score:.2f}"]
    if angle_deg is not None:
        bits.append(f"躯干{angle_deg:.0f}°")
    else:
        bits.append("躯干角度不可用")
    bits.append(f"宽高比{aspect:.2f}")
    bits.append(f"髋高{hip_rel:.2f}")

    return FallAssessment(
        score=score,
        is_fall=is_fall,
        angle_deg=angle_deg,
        aspect=aspect,
        hip_rel=hip_rel,
        keypoints_ok=np_ok,
        reason="，".join(bits),
        bbox=(x1, y1, x2, y2),
    )


@runtime_checkable
class PoseEstimator(Protocol):
    def estimate(self, frame: Any, boxes: Any = None) -> FallAssessment | None:
        ...


class YoloPoseEstimator:
    """ultralytics 姿态模型封装（默认 yolov8n-pose.pt）。

    与 YoloDetector 一样延迟加载 + 加锁：模型实例不是线程安全的，
    多个摄像头共享一个实例时必须串行推理（这一点在容量评估里已标注为瓶颈）。
    """

    def __init__(
        self,
        model_name: str = "yolov8n-pose.pt",
        conf: float = 0.5,
        device: str = "cpu",
        fall_threshold: float = 0.6,
        min_kpt_conf: float = 0.3,
        *,
        use_roi: bool = True,
        roi_pad: float = 1.2,
        roi_min_gain_ratio: float = 0.5,
        roi_min_side: int = 256,
    ) -> None:
        self.model_name = model_name
        self.conf = conf
        self.device = device
        self.fall_threshold = fall_threshold
        self.min_kpt_conf = min_kpt_conf
        self.use_roi = use_roi
        self.roi_pad = roi_pad
        self.roi_min_gain_ratio = roi_min_gain_ratio
        self.roi_min_side = roi_min_side
        self._model: Any = None
        self._lock = threading.Lock()
        self._load_error = ""

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                try:
                    from ultralytics import YOLO  # 延迟导入
                except ImportError as exc:
                    self._load_error = f"未安装 ultralytics: {exc}"
                    raise RuntimeError(self._load_error) from exc
                self._model = YOLO(self.model_name)
                try:
                    self._model.to(self.device)
                except Exception:  # noqa: BLE001
                    pass
            return self._model

    def estimate_all(self, frame: Any, boxes: Any = None) -> list[FallAssessment]:
        """D5：对画面里**每一个**检出的人做姿态判断，供门控"任一倒地即放行"。

        P1-4：给了 boxes 且启用 ROI 时，先按最大 person 框裁出 ROI 并放大再推理，
        关键点/框随后映射回原帧坐标，并用**原帧尺寸**评分
        （hip_rel 的相对高度语义不能变）。
        """
        shape = tuple(getattr(frame, "shape", (0, 0)))
        roi_info: dict[str, Any] | None = None
        infer_frame = frame
        offset = (0, 0)
        scale = 1.0

        if self.use_roi and boxes:
            from .roi import prepare_roi

            prep = prepare_roi(
                frame, boxes, pad=self.roi_pad,
                min_gain_ratio=self.roi_min_gain_ratio, min_side=self.roi_min_side,
            )
            if prep is not None:
                infer_frame, offset, scale, roi_info = prep

        model = self._ensure_model()
        with self._lock:
            results = model(infer_frame, conf=self.conf, verbose=False)
        if not results:
            return []
        result = results[0]
        kp = getattr(result, "keypoints", None)
        if kp is None or len(kp) == 0:
            return []
        data_all = getattr(kp, "data", None)
        if data_all is None or len(data_all) == 0:
            return []
        boxes_obj = getattr(result, "boxes", None)

        out: list[FallAssessment] = []
        for i in range(len(data_all)):
            row = data_all[i]
            try:
                row = row.cpu().numpy() if hasattr(row, "cpu") else np.asarray(row)  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                continue
            # 无检测时 ultralytics 可能给出空关键点张量（如 shape (0,51)），
            # 直接评分会凭默认宽高比算出伪造的 0.2 分，必须跳过。
            if getattr(row, "ndim", 0) != 2 or row.shape[0] == 0:
                continue
            if boxes_obj is not None and i < len(boxes_obj):
                try:
                    bbox = tuple(float(v) for v in boxes_obj.xyxy[i].tolist())
                except Exception:  # noqa: BLE001
                    bbox = self._bbox_from_kpts(row)
            else:
                bbox = self._bbox_from_kpts(row)

            if roi_info is not None:
                from .roi import map_box_scaled, map_points_scaled

                row = map_points_scaled(row, offset, scale)
                bbox = map_box_scaled(bbox, offset, scale)

            assess = assess_pose(
                row,
                bbox,
                shape,  # 原帧尺寸：hip_rel 才有正确的相对高度语义
                threshold=self.fall_threshold,
                min_kpt_conf=self.min_kpt_conf,
            )
            if roi_info is not None:
                assess.roi = roi_info
            out.append(assess)
        return out

    def estimate(self, frame: Any, boxes: Any = None) -> FallAssessment | None:
        """兼容单值接口：返回面积最大的那个人的姿态判断；画面没人返回 None。"""
        items = self.estimate_all(frame, boxes)
        if not items:
            return None
        return max(items, key=lambda a: (a.bbox[2] - a.bbox[0]) * (a.bbox[3] - a.bbox[1]))

    @staticmethod
    def _bbox_from_kpts(row: Any) -> tuple[float, float, float, float]:
        try:
            xs = [float(p[0]) for p in row]
            ys = [float(p[1]) for p in row]
            return (min(xs), min(ys), max(xs), max(ys))
        except Exception:  # noqa: BLE001
            return (0.0, 0.0, 0.0, 0.0)


class StubPoseEstimator:
    """按脚本返回姿态结果，用于无模型自测与演示模式。

    脚本项可以是 bool / dict / FallAssessment，超出长度后重复最后一项。
    默认脚本是"确认倒地"，这样演示模式一开场就能跑通摔倒链路。
    """

    def __init__(self, script: list[Any] | None = None, threshold: float = 0.6) -> None:
        self.script = script if script is not None else [{"is_fall": True, "score": 0.85}]
        self.threshold = threshold
        self.calls = 0

    def estimate_all(self, frame: Any, boxes: Any = None) -> list[FallAssessment]:
        """逐人脚本：脚本项为 list[dict] 时返回多人的评估结果（回归多人场景用）。"""
        item = self.script[min(self.calls, len(self.script) - 1)] if self.script else None
        if isinstance(item, list):
            self.calls += 1
            out: list[FallAssessment] = []
            for sub in item:
                saved = self.script
                self.script = [sub]
                try:
                    a = self.estimate(frame, boxes)
                finally:
                    self.script = saved
                if a is not None:
                    out.append(a)
            return out
        a = self.estimate(frame, boxes)
        return [a] if a is not None else []

    def estimate(self, frame: Any, boxes: Any = None) -> FallAssessment | None:
        self.calls += 1
        if not self.script:
            return None
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if item is None:
            return None
        if isinstance(item, FallAssessment):
            return item
        if isinstance(item, bool):
            return FallAssessment(
                score=0.9 if item else 0.1,
                is_fall=item,
                angle_deg=80.0 if item else 5.0,
                aspect=1.4 if item else 0.4,
                hip_rel=0.8 if item else 0.5,
                keypoints_ok=17,
                reason="stub",
            )
        data = dict(item)
        score = float(data.get("score", 0.85 if data.get("is_fall") else 0.1))
        return FallAssessment(
            score=score,
            is_fall=bool(data.get("is_fall", score >= self.threshold)),
            angle_deg=data.get("angle_deg", 80.0 if score >= self.threshold else 5.0),
            aspect=float(data.get("aspect", 1.4 if score >= self.threshold else 0.4)),
            hip_rel=float(data.get("hip_rel", 0.8 if score >= self.threshold else 0.5)),
            keypoints_ok=int(data.get("keypoints_ok", 17)),
            reason=str(data.get("reason", "stub")),
        )
