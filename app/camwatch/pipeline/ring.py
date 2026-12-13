"""帧环形缓冲。

为什么要单独一层缓冲：
  巡检期 5 秒才取一帧，靠"当前帧"是还原不了动作起因的；
  触发后需要 [触发前 pre_buffer_s, 当前] 的连续帧才能让 VLM 看清"从站到倒"的过程。
  因此 worker 每取一帧就塞进环形缓冲，窗口按时间戳切片取回。

容量按帧数限制（默认 300），内存占用 ≈ 300 × 640×360×3 ≈ 200MB 上限，
所以 target_width 才默认压到 640。超过上限自动丢弃最旧的帧。
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FrameItem:
    ts: float                                    # 取帧时刻（monotonic）
    frame: Any                                   # BGR ndarray
    detections: list[Any] = field(default_factory=list)
    # 帧来源：main=主循环全尺寸采样，prefetch=P1-3 后台预取小图。
    # 证据里按来源统计窗口前段，避免用"时间戳 <= trigger_ts"误把主 ring 的触发帧算成预取帧。
    source: str = "main"


class FrameRing:
    """线程安全的定长帧缓冲，支持按时间窗口切片。"""

    def __init__(self, max_frames: int = 300) -> None:
        self.max_frames = max(1, int(max_frames))
        self._items: deque[FrameItem] = deque(maxlen=self.max_frames)
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def add(
        self, ts: float, frame: Any, detections: list[Any] | None = None, *, source: str = "main"
    ) -> None:
        with self._lock:
            self._items.append(FrameItem(ts, frame, list(detections or []), source))

    def latest(self) -> FrameItem | None:
        with self._lock:
            return self._items[-1] if self._items else None

    def window(self, start_ts: float, end_ts: float) -> list[FrameItem]:
        """取出 [start_ts, end_ts] 内的帧，按时间升序。

        缓冲里没有更早的帧时（例如刚启动），返回能拿到的部分；
        end_ts 之后的帧不会被包含，避免窗口越滚越长。
        """
        with self._lock:
            return [it for it in self._items if start_ts <= it.ts <= end_ts]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
