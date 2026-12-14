"""单 RTSP 连接的共享帧源。

唯一取帧线程拥有 VideoCapture；识别线程只消费最新帧，预取缩略图也从同一帧生成。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..pipeline.ring import FrameItem, FrameRing

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrameSnapshot:
    frame_id: int
    capture_ts: float
    frame: Any


class SharedFrameSource:
    """一条视频流、一个生产者、最新帧覆盖式发布。"""

    def __init__(
        self,
        stream: Any,
        *,
        thumb_ring: FrameRing | None = None,
        thumbnail: Callable[[Any], Any] | None = None,
        prefetch_enabled: bool = False,
        prefetch_fps: float = 4.0,
        max_frame_age_s: float = 2.0,
        reconnect_interval_s: float = 2.0,
        rebuild_allowed: Callable[[], bool] | None = None,
    ) -> None:
        self.stream = stream
        self.thumb_ring = thumb_ring
        self._thumbnail = thumbnail
        self.prefetch_enabled = prefetch_enabled and thumb_ring is not None and thumbnail is not None
        self.prefetch_fps = max(1.0, float(prefetch_fps))
        self.max_frame_age_s = max(0.1, float(max_frame_age_s))
        self.reconnect_interval_s = max(0.01, float(reconnect_interval_s))
        self.rebuild_allowed = rebuild_allowed or (lambda: True)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest: FrameSnapshot | None = None
        self._frame_id = 0
        self._decoded_frames = 0
        self._dropped_frames = 0
        self._prefetch_frames = 0
        self._decode_times: list[float] = []
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="camwatch-shared-stream", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=timeout)
        # read() 可能阻塞在媒体 socket 上；关闭连接以解除阻塞，不无限等待。
        try:
            self.stream.close()
        except Exception:  # noqa: BLE001
            pass
        if th and th.is_alive():
            th.join(timeout=timeout)

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    def latest(self, *, now: float | None = None) -> FrameSnapshot | None:
        now = time.monotonic() if now is None else now
        with self._lock:
            item = self._latest
            if item is None or now - item.capture_ts > self.max_frame_age_s:
                return None
            return item

    def health(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            self._decode_times = [t for t in self._decode_times if now - t <= 2.0]
            fps = (
                (len(self._decode_times) - 1) / (self._decode_times[-1] - self._decode_times[0])
                if len(self._decode_times) >= 2 and self._decode_times[-1] > self._decode_times[0]
                else 0.0
            )
            latest = self._latest
            base = {
                "rtsp_connections": 1,
                "decoded_frames": self._decoded_frames,
                "dropped_frames": self._dropped_frames,
                "prefetch_frames": self._prefetch_frames,
                "decoded_fps": round(fps, 1),
                "last_frame_age_s": round(now - latest.capture_ts, 2) if latest else 0.0,
                "thread_alive": bool(self._thread and self._thread.is_alive()),
            }
        base.update(self._stream_health())
        return base

    def _stream_health(self) -> dict[str, Any]:
        """兼容 VideoStream.health 属性和测试假流的 health() 方法。"""
        raw = getattr(self.stream, "health", None)
        try:
            value = raw() if callable(raw) else raw
            return dict(value or {})
        except Exception:  # noqa: BLE001
            return {}

    def _invalidate(self) -> None:
        with self._lock:
            self._latest = None
            self._decode_times.clear()

    def _publish(self, frame: Any, capture_ts: float) -> FrameSnapshot:
        with self._lock:
            self._frame_id += 1
            item = FrameSnapshot(self._frame_id, capture_ts, frame)
            self._latest = item
            self._decoded_frames += 1
            self._decode_times.append(capture_ts)
            if len(self._decode_times) > 512:
                self._decode_times = self._decode_times[-512:]
            return item

    def _next_prefetch_ts(self, capture_ts: float) -> float:
        interval = 1.0 / self.prefetch_fps
        return capture_ts + interval - (capture_ts % interval)

    def _run(self) -> None:
        interval = 1.0 / self.prefetch_fps
        next_prefetch = 0.0
        next_open = 0.0
        last_reconnects = -1
        needs_flush = True
        logger.info("共享帧源启动：单 RTSP 连接，prefetch=%s", self.prefetch_enabled)
        while not self._stop.is_set():
            try:
                if not self.stream.is_opened:
                    self._invalidate()
                    now = time.monotonic()
                    if now < next_open:
                        self._stop.wait(min(self.reconnect_interval_s, next_open - now))
                        continue
                    next_open = now + self.reconnect_interval_s
                    if not self.stream.open():
                        self._count_drop()
                        self._stop.wait(self.reconnect_interval_s)
                        continue
                    needs_flush = True
                else:
                    # 主动重建只由本线程执行；触发/VLM 窗口期间延后到巡检期。
                    fn = getattr(self.stream, "ensure_fresh", None)
                    if callable(fn) and self.rebuild_allowed():
                        reason = fn()
                        if reason:
                            logger.info("巡检期重建视频流: %s", reason)
                            self._invalidate()
                            needs_flush = True
                            next_open = time.monotonic() + self.reconnect_interval_s

                reconnects = int(self._stream_health().get("reconnects", 0) or 0)
                if last_reconnects >= 0 and reconnects != last_reconnects:
                    self._invalidate()
                last_reconnects = reconnects

                # 顺序读取，不 drain：唯一生产者持续解码，识别线程按需覆盖式取最新帧。
                frame = self.stream.read(latest=needs_flush)
                if frame is None:
                    self._count_drop()
                    self._stop.wait(0.01)
                    continue
                needs_flush = False
                capture_ts = time.monotonic()
                self._publish(frame, capture_ts)
                if self.prefetch_enabled and capture_ts >= next_prefetch:
                    thumb = self._thumbnail(frame)
                    self.thumb_ring.add(capture_ts, thumb, source="prefetch")
                    with self._lock:
                        self._prefetch_frames += 1
                    # 以实际节拍为基准，慢机器上不补生成积压的小图。
                    next_prefetch = self._next_prefetch_ts(capture_ts)
                    if next_prefetch <= capture_ts:
                        next_prefetch = capture_ts + interval
            except Exception as exc:  # noqa: BLE001 - 单帧异常不应杀死唯一生产者
                logger.warning("共享帧源取帧异常: %s", exc)
                self._count_drop()
                self._stop.wait(self.reconnect_interval_s)
        self._invalidate()
        logger.info("共享帧源停止")

    def _count_drop(self) -> None:
        with self._lock:
            self._dropped_frames += 1
