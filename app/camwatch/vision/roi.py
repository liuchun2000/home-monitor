"""ROI 裁剪工具：把 person 框外扩成感兴趣区域，并把结果映射回原帧坐标。

为什么要裁剪：
  远距离下人体在整帧里可能只有 60×120 像素，姿态模型的关键点会明显抖动。
  先把人框外扩 1.2 倍裁出来，人在这块小图里占比大得多，关键点更稳；
  但评分仍用**原帧坐标系**（assess_pose 的 hip_rel 依赖画面高度），
  所以检测在 ROI 上做，坐标映射回原帧后再打分。

纯 numpy/原生实现，不 import opencv，便于无模型环境自测。
"""

from __future__ import annotations

from typing import Any


def to_xyxy(box: Any) -> tuple[float, float, float, float]:
    """把 Detection / (x1,y1,x2,y2) 统一成 xyxy 浮点元组。"""
    if hasattr(box, "bbox"):
        box = box.bbox
    x1, y1, x2, y2 = box
    return float(x1), float(y1), float(x2), float(y2)


def box_area(box: Any) -> float:
    x1, y1, x2, y2 = to_xyxy(box)
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def largest_box(boxes: Any, *, min_area: float = 1.0) -> tuple[float, float, float, float] | None:
    """从一组框里挑面积最大的；空或全无效时返回 None。"""
    best: tuple[float, float, float, float] | None = None
    best_area = min_area
    for b in boxes or []:
        try:
            xyxy = to_xyxy(b)
        except (TypeError, ValueError):
            continue
        area = max(0.0, xyxy[2] - xyxy[0]) * max(0.0, xyxy[3] - xyxy[1])
        if area > best_area:
            best, best_area = xyxy, area
    return best


def area_ratio(box: Any, frame_shape: tuple[int, ...]) -> float:
    """框面积占整帧比例，用来判断裁剪有没有收益。"""
    if len(frame_shape) < 2:
        return 0.0
    h, w = float(frame_shape[0]), float(frame_shape[1])
    if h <= 0 or w <= 0:
        return 0.0
    return box_area(box) / (w * h)


def _clamp(box: tuple[float, float, float, float], w: int, h: int) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = box
    x1 = max(0.0, min(float(x1), w - 1))
    x2 = max(0.0, min(float(x2), w - 1))
    y1 = max(0.0, min(float(y1), h - 1))
    y2 = max(0.0, min(float(y2), h - 1))
    if x2 <= x1:
        x2 = min(float(w - 1), x1 + 1)
    if y2 <= y1:
        y2 = min(float(h - 1), y1 + 1)
    return x1, y1, x2, y2


def expand_box(
    box: Any, frame_shape: tuple[int, ...], pad: float = 1.2
) -> tuple[float, float, float, float]:
    """按中心等比外扩（pad=1.2 即每边多留 10%），并裁剪到画面内。"""
    h, w = int(frame_shape[0]), int(frame_shape[1])
    x1, y1, x2, y2 = to_xyxy(box)
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    bw, bh = max(1.0, (x2 - x1) * pad), max(1.0, (y2 - y1) * pad)
    return _clamp((cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0), w, h)


def crop(frame: Any, box: Any) -> tuple[Any, tuple[int, int]]:
    """裁出 ROI，返回 (子图, offset)。offset 用于把子图坐标映射回原帧。"""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = (int(v) for v in to_xyxy(box))
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 - x1 < 1:
        x2 = min(w, x1 + 1)
    if y2 - y1 < 1:
        y2 = min(h, y1 + 1)
    return frame[y1:y2, x1:x2], (x1, y1)


def map_points(points: Any, offset: tuple[int, int]) -> list[list[float]]:
    """把 (17,3) 关键点 / 嵌套列表的每个点加上 offset，返回列表。"""
    ox, oy = offset
    out: list[list[float]] = []
    for row in points:
        vals = [float(v) for v in row]
        if len(vals) >= 2:
            vals[0] += ox
            vals[1] += oy
        out.append(vals)
    return out


def map_box(box: Any, offset: tuple[int, int]) -> tuple[float, float, float, float]:
    ox, oy = offset
    x1, y1, x2, y2 = to_xyxy(box)
    return x1 + ox, y1 + oy, x2 + ox, y2 + oy


def _resize(frame: Any, scale: float) -> Any:
    """按比例放大/缩小；无 opencv 时用 numpy 最近邻重复实现，保证可无依赖运行。"""
    if abs(scale - 1.0) < 1e-6:
        return frame
    h, w = frame.shape[:2]
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    try:
        import cv2  # type: ignore
        return cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_LINEAR)
    except Exception:  # noqa: BLE001 - numpy 回退（最近邻）
        import numpy as np
        xs = [min(w - 1, int(i / scale)) for i in range(nw)]
        ys = [min(h - 1, int(j / scale)) for j in range(nh)]
        return frame[np.ix_(ys, xs)]


def prepare_roi(
    frame: Any,
    boxes: Any,
    *,
    pad: float = 1.2,
    min_gain_ratio: float = 0.5,
    min_side: int = 256,
    max_scale: float = 4.0,
) -> tuple[Any, tuple[int, int], float, dict[str, Any]] | None:
    """裁剪+放大出 ROI，返回 (roi图, offset, scale, roi说明)。

    检测在放大后的 ROI 上做（人占比更大，关键点更稳）；调用方需把检测出的
    关键点/框用 map_points_scaled / map_box_scaled 映射回原帧，再用原帧尺寸评分。

    当人框已占画面较大比例（>= min_gain_ratio）时返回 None，表示无需裁剪——
    这时直接用原帧推理，避免无收益的放大反而放大噪声。
    """
    h, w = frame.shape[:2]
    expanded = select_roi(boxes, (h, w), pad=pad, min_gain_ratio=min_gain_ratio)
    if expanded is None or not expanded[0]:
        return None
    roi_box = expanded[0]
    roi, offset = crop(frame, roi_box)
    box_h = max(1.0, roi_box[3] - roi_box[1])
    scale = max(1.0, min(max_scale, float(min_side) / box_h))
    roi = _resize(roi, scale)
    info = {
        "applied": True,
        "pad": pad,
        "offset": list(offset),
        "scale": round(scale, 3),
        "source": [round(v, 1) for v in roi_box],
        "detail": expanded[1],
    }
    return roi, offset, scale, info


def map_points_scaled(points: Any, offset: tuple[int, int], scale: float) -> list[list[float]]:
    """把放大 ROI 坐标系里的关键点映射回原帧：p / scale + offset。"""
    ox, oy = offset
    s = scale if scale > 1e-6 else 1.0
    out: list[list[float]] = []
    for row in points:
        vals = [float(v) for v in row]
        if len(vals) >= 2:
            vals[0] = vals[0] / s + ox
            vals[1] = vals[1] / s + oy
        out.append(vals)
    return out


def map_box_scaled(
    box: Any, offset: tuple[int, int], scale: float
) -> tuple[float, float, float, float]:
    ox, oy = offset
    s = scale if scale > 1e-6 else 1.0
    x1, y1, x2, y2 = to_xyxy(box)
    return x1 / s + ox, y1 / s + oy, x2 / s + ox, y2 / s + oy


def select_roi(
    boxes: Any,
    frame_shape: tuple[int, ...],
    *,
    pad: float = 1.2,
    min_gain_ratio: float = 0.5,
) -> tuple[tuple[float, float, float, float] | None, dict[str, Any]]:
    """决定是否裁剪，返回 (裁剪框 or None, roi 说明)。

    框太小才裁（area_ratio < min_gain_ratio 才有收益）；人已经占满画面就跳过。

    P3：多人同框时取所有框的并集，而不是只挑面积最大的那个——原来只放大
    最大人框会把其他人的脸/人体裁掉（家人 + 陌生人同框时漏检陌生人）。
    并集已占画面较大比例时干脆不裁，直接用全图检测，同样不会丢人。
    """
    valid: list[tuple[float, float, float, float]] = []
    for b in boxes or []:
        try:
            valid.append(to_xyxy(b))
        except (TypeError, ValueError):
            continue
    info: dict[str, Any] = {"applied": False, "pad": pad}
    if not valid:
        return None, info
    union = (
        min(b[0] for b in valid), min(b[1] for b in valid),
        max(b[2] for b in valid), max(b[3] for b in valid),
    )
    if area_ratio(union, frame_shape) >= min_gain_ratio:
        info["reason"] = "人框已占画面较大比例（含多人并集），跳过裁剪"
        return None, info
    expanded = expand_box(union, frame_shape, pad)
    info.update(
        applied=True,
        source=[round(v, 1) for v in union],
        roi=[round(v, 1) for v in expanded],
        boxes_merged=len(valid),
    )
    return expanded, info
