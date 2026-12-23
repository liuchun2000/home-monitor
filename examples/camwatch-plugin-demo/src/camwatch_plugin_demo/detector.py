"""极简帧差检测器：用 numpy 比较相邻帧亮度均值差，零重依赖。"""

from __future__ import annotations

from typing import Any

import numpy as np

from camwatch.plugins import Detection


class FrameDeltaDetector:
    """演示 Detector 契约；首帧建立基线，之后帧差超过阈值即报一个 person。"""

    camwatch_contract = "1.1"

    def __init__(self, *, threshold: float = 0.02) -> None:
        self.threshold = threshold
        self._prev: np.ndarray | None = None
        self.closed = 0

    def detect(self, frame: Any) -> list[Detection]:
        if frame is None:
            return []
        arr = np.asarray(frame)
        if arr.ndim < 2:
            return []
        gray = arr.mean(axis=2) if arr.ndim == 3 else arr
        step_y, step_x = max(1, gray.shape[0] // 64), max(1, gray.shape[1] // 64)
        small = gray[::step_y, ::step_x] / 255.0
        if self._prev is None:
            self._prev = small
            return []
        diff = float(np.mean(np.abs(small - self._prev)))
        self._prev = small
        if diff < self.threshold:
            return []
        conf = min(0.99, max(0.5, diff * 10))
        return [Detection("person", conf, (0.0, 0.0, float(arr.shape[1]), float(arr.shape[0])))]

    def close(self) -> None:
        self.closed += 1
