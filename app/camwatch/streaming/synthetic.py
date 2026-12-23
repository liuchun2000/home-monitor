"""演示用的合成视频源。

作用：没有摄像头、没装 opencv 也能把"取帧 → 检测 → 采样 → VLM → 落库"整条链路跑起来。
画面是一个缓慢横向移动的亮块（模拟人在走动），外加左上角的时间戳进度条。

只依赖 numpy，不需要 opencv：帧就是 (H, W, 3) 的 uint8 数组，
StubVlm 不会真的编码它，YOLO 也不会被调用（演示模式注入的是 StubDetector）。
"""

from __future__ import annotations

import threading
import time
from typing import Any

import numpy as np


class SyntheticStream:
    """按 fps 生成画面的假流，接口与 VideoStream 对齐（read/close/is_opened）。"""

    def __init__(self, width: int = 640, height: int = 360, fps: float = 25.0) -> None:
        self.width = width
        self.height = height
        self.fps = max(1.0, float(fps))
        self._interval = 1.0 / self.fps
        self._lock = threading.Lock()
        self._next_ts = 0.0
        self._frame_no = 0
        self._last_error = ""
        self._opened = True
        # 与 VideoStream 对齐的健康参数默认值；宿主可通过 configure_health 下发覆盖
        self.max_age_s = 0.0
        self.max_consecutive_failures = 3
        self.failure_burst = 5
        self.failure_window_s = 60.0
        self.frozen_timeout_s = 90.0

    def configure_health(self, config: Any) -> None:
        """可选能力 ``ConfigurableStreamSource``：接收宿主健康参数。"""
        self.max_age_s = max(0.0, float(config.max_age_s))
        self.max_consecutive_failures = max(1, int(config.max_consecutive_failures))
        self.failure_burst = max(1, int(config.failure_burst))
        self.failure_window_s = max(1.0, float(config.failure_window_s))
        self.frozen_timeout_s = max(0.0, float(config.frozen_timeout_s))

    # ---------------------------------------------------------------- lifecycle
    @property
    def is_opened(self) -> bool:
        return self._opened

    @property
    def last_error(self) -> str:
        return self._last_error

    def close(self) -> None:
        self._opened = False

    def open(self) -> bool:
        self._opened = True
        return True

    # ---------------------------------------------------------------- read
    def read(self, *, latest: bool = True) -> Any | None:
        """取一帧合成画面。latest=True 时会等待到下一个节拍，模拟真实流的时间间隔。"""
        now = time.monotonic()
        with self._lock:
            if self._next_ts == 0.0:
                self._next_ts = now
            if latest and now < self._next_ts:
                wait = self._next_ts - now
            else:
                wait = 0.0
        if wait > 0:
            time.sleep(min(wait, self._interval))
        with self._lock:
            now = time.monotonic()
            # 落后时直接跳到当前节拍，避免积压导致越取越快
            if now - self._next_ts > self._interval * 5:
                self._next_ts = now
            self._next_ts += self._interval
            self._frame_no += 1
            return self._render(self._frame_no)

    def _render(self, n: int) -> Any:
        frame = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        # 背景横向渐变，避免全黑
        ramp = np.linspace(20, 60, self.width, dtype=np.uint8)
        frame[:, :, 2] = ramp[None, :]
        frame[:, :, 1] = ramp[None, :] // 2

        # 移动的"人"：约 60×140 的亮块
        bw, bh = 60, 140
        x = int((n * 6) % max(1, self.width - bw))
        y = (self.height - bh) // 2
        frame[y : y + bh, x : x + bw, :] = 220

        # 顶部进度条
        bar_w = int(self.width * ((n % 60) / 60.0))
        frame[0:4, 0:bar_w, 1] = 255
        return frame
