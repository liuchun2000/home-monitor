"""单 RTSP 连接的共享帧源。

唯一取帧线程拥有 VideoCapture；识别线程只消费最新帧，预取缩略图也从同一帧生成。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from ..pipeline.ring import FrameRing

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
        buffer_s: float = 0.0,
        motion_enabled: bool = False,
        motion_fps: float = 4.0,
        motion_diff_width: int = 160,
        motion_threshold: float = 0.02,
        motion_hold_s: float = 8.0,
    ) -> None:
        self.stream = stream
        self.thumb_ring = thumb_ring
        self._thumbnail = thumbnail
        self.prefetch_enabled = prefetch_enabled and thumb_ring is not None and thumbnail is not None
        self.prefetch_fps = max(1.0, float(prefetch_fps))
        self.buffer_s = max(0.0, float(buffer_s))
        # 缓冲开启时，发布时刻 = 到达时刻 + buffer_s。若 max_frame_age_s 与 buffer_s
        # 同值，释放线程只要抖动 > 几毫秒，latest() 就会把刚发布的帧判成陈旧，
        # 主循环误进 CONNECTING。留出 1s 余量吸收抖动。
        age = max(0.1, float(max_frame_age_s))
        if self.buffer_s > 0:
            age = max(age, self.buffer_s + 1.0)
        self.max_frame_age_s = age
        self.reconnect_interval_s = max(0.01, float(reconnect_interval_s))
        self.rebuild_allowed = rebuild_allowed or (lambda: True)
        # 链路延迟/抖动较大时，先在内存里缓冲几秒再交给识别（识别晚几秒是可接受的），
        # 缓冲的帧按原始到达节奏延迟 buffer_s 秒发布，时间轴整体平移、内部相对时序不变。
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._delay_lock = threading.Lock()
        self._delay_q: deque[tuple[float, Any]] = deque()
        self._latest: FrameSnapshot | None = None
        self._frame_id = 0
        self._decoded_frames = 0
        self._dropped_frames = 0
        self._prefetch_frames = 0
        # P1：延迟队列深度观测（瞬时/高水位/容量/溢出），供积压趋势判断
        self._delay_high_water = 0
        self._delay_dropped = 0
        self._decode_times: list[float] = []
        self._thread: threading.Thread | None = None
        self._release_thread: threading.Thread | None = None
        self._next_prefetch = 0.0
        # C1 运动信号：取帧线程按 motion_fps 对缩略帧做帧差，命中记一次时间戳。
        # 只在 motion_enabled 且存在 motion 规则时启用（由 worker 决定传入）。
        self.motion_enabled = bool(motion_enabled)
        self.motion_fps = max(1.0, float(motion_fps))
        self.motion_diff_width = max(32, int(motion_diff_width))
        self.motion_threshold = float(motion_threshold)
        self.motion_hold_s = max(0.1, float(motion_hold_s))
        self._motion_lock = threading.Lock()
        self._motion_last_ts = 0.0       # 最近一次检出运动的时刻（monotonic）
        self._prev_motion_thumb: Any = None
        self._next_motion = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        if self.buffer_s > 0:
            self._release_thread = threading.Thread(
                target=self._release_delay, name="camwatch-delay-release", daemon=True
            )
            self._release_thread.start()
        self._thread = threading.Thread(target=self._run, name="camwatch-shared-stream", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        self._stop.set()
        for th in (self._thread, self._release_thread):
            if th and th.is_alive():
                th.join(timeout=timeout)
        # read() 可能阻塞在媒体 socket 上；关闭连接以解除阻塞，不无限等待。
        try:
            self.stream.close()
        except Exception:  # noqa: BLE001
            pass
        for th in (self._thread, self._release_thread):
            if th and th.is_alive():
                th.join(timeout=timeout)
        with self._delay_lock:
            self._delay_q.clear()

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

    def motion_active(self, now: float) -> bool:
        """C1：当前是否处于运动期（供 motion 模式规则的 IDLE 评估节拍用）。"""
        if not self.motion_enabled:
            return False
        with self._motion_lock:
            return (now - self._motion_last_ts) < self.motion_hold_s

    def _motion_thumbnail(self, frame: Any) -> Any:
        """帧差用的小缩略图：灰度化 + 缩到 motion_diff_width，最小化 CPU。"""
        try:
            import cv2
            import numpy as np
            h, w = frame.shape[:2]
            if w > self.motion_diff_width:
                scale = self.motion_diff_width / float(w)
                small = cv2.resize(
                    frame, (self.motion_diff_width, max(1, int(h * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            else:
                small = frame
            if small.ndim == 3:
                small = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            return np.asarray(small, dtype=np.int16)
        except Exception:  # noqa: BLE001 - 缺依赖/异常帧时退回廉价 numpy 灰度切片
            try:
                import numpy as np
                step = max(1, frame.shape[1] // self.motion_diff_width)
                gray = np.asarray(frame[::step, ::step], dtype=np.int16)
                return gray.mean(axis=2) if gray.ndim == 3 else gray
            except Exception:
                return None

    def _detect_motion(self, frame: Any, capture_ts: float) -> None:
        """按 motion_fps 对缩略帧做灰度差，变化像素占比超阈值即记一次运动。"""
        if capture_ts < self._next_motion:
            return
        self._next_motion = capture_ts + 1.0 / self.motion_fps
        thumb = self._motion_thumbnail(frame)
        if thumb is None:
            return
        with self._motion_lock:
            prev = self._prev_motion_thumb
            self._prev_motion_thumb = thumb
            if prev is None or prev.shape != thumb.shape:
                return
            try:
                import numpy as np
                diff = np.abs(thumb - prev)
                ratio = float(np.count_nonzero(diff > 24)) / diff.size
            except Exception:  # noqa: BLE001
                return
            if ratio >= self.motion_threshold:
                self._motion_last_ts = capture_ts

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
            with self._delay_lock:
                delay_len = len(self._delay_q)
            cap = self._delay_cap()
            base = {
                "rtsp_connections": 1,
                "decoded_frames": self._decoded_frames,
                "dropped_frames": self._dropped_frames,
                "prefetch_frames": self._prefetch_frames,
                "decoded_fps": round(fps, 1),
                "last_frame_age_s": round(now - latest.capture_ts, 2) if latest else 0.0,
                "buffer_s": round(self.buffer_s, 2),
                # P1：延迟队列深度（此前只有累计 dropped_frames，看不出瞬时积压）
                "delay_queue_len": delay_len,
                "delay_queue_cap": cap,
                "delay_queue_high_water": self._delay_high_water,
                "delay_queue_fill_pct": round(100.0 * delay_len / cap, 1) if cap else 0.0,
                "delay_queue_dropped": self._delay_dropped,
                "thread_alive": bool(self._thread and self._thread.is_alive()),
            }
        base.update(self._stream_health())
        return base

    def _delay_cap(self) -> int:
        """与 _run 里的容量估算保持一致，避免 health 显示与实际不一致。"""
        return max(16, int(self.buffer_s * max(30.0, self.prefetch_fps)) + 8) if self.buffer_s > 0 else 0

    def _stream_health(self) -> dict[str, Any]:
        """兼容 VideoStream.health 属性和测试假流的 health() 方法。"""
        raw: Any = getattr(self.stream, "health", None)
        try:
            value = raw() if callable(raw) else raw
            return dict(value or {})
        except Exception:  # noqa: BLE001
            return {}

    def _invalidate(self) -> None:
        with self._lock:
            self._latest = None
            self._decode_times.clear()
        with self._delay_lock:
            self._delay_q.clear()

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

    def _publish_and_prefetch(self, frame: Any, capture_ts: float) -> None:
        """发布一帧并按节拍生成预取缩略图。缓冲开启时由释放线程调用。"""
        self._publish(frame, capture_ts)
        if self.motion_enabled:
            self._detect_motion(frame, capture_ts)
        if not self.prefetch_enabled:
            return
        if capture_ts < self._next_prefetch:
            return
        interval = 1.0 / self.prefetch_fps
        # 构造时 prefetch_enabled 已保证两者非空；这里仅作类型收窄
        thumb_ring, thumbnail = self.thumb_ring, self._thumbnail
        if thumb_ring is None or thumbnail is None:
            return
        thumb_ring.add(capture_ts, thumbnail(frame), source="prefetch")
        with self._lock:
            self._prefetch_frames += 1
        # 以实际节拍为基准，慢机器上不补生成积压的小图。
        self._next_prefetch = self._next_prefetch_ts(capture_ts)
        if self._next_prefetch <= capture_ts:
            self._next_prefetch = capture_ts + interval

    def _release_delay(self) -> None:
        """延迟缓冲释放线程：帧至少缓冲 buffer_s 秒后才发布，时间轴整体后移 buffer_s。"""
        while not self._stop.is_set():
            now = time.monotonic()
            due: list[tuple[float, Any]] = []
            with self._delay_lock:
                while self._delay_q and now - self._delay_q[0][0] >= self.buffer_s:
                    due.append(self._delay_q.popleft())
            for arrival_ts, frame in due:
                if self._stop.is_set():
                    break
                # 用到达时间 + buffer_s 作为发布时刻，保持帧间相对时序不变。
                self._publish_and_prefetch(frame, arrival_ts + self.buffer_s)
            # 没到期的帧等待下一个短周期再检查（吸收到达抖动/突发）。
            self._stop.wait(0.01)

    def _next_prefetch_ts(self, capture_ts: float) -> float:
        interval = 1.0 / self.prefetch_fps
        return capture_ts + interval - (capture_ts % interval)

    def _run(self) -> None:
        next_open = 0.0
        last_reconnects = -1
        needs_flush = True
        logger.info(
            "共享帧源启动：单 RTSP 连接，prefetch=%s，buffer=%.1fs",
            self.prefetch_enabled, self.buffer_s,
        )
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
                if self.buffer_s > 0:
                    # 延迟缓冲：只入队，由释放线程按 buffer_s 延迟发布，吸收网络抖动。
                    # 防御：缓冲不应无限增长。按约 30fps 估算容量上限；
                    # 满了丢"新到帧"而不是"最旧帧"，否则最早的帧还没到期就被丢掉，
                    # 队列永远凑不齐 buffer_s 的延迟，延迟发布就会失效。
                    cap = self._delay_cap()
                    drop = False
                    with self._delay_lock:
                        if len(self._delay_q) >= cap:
                            drop = True
                        else:
                            self._delay_q.append((capture_ts, frame))
                            depth = len(self._delay_q)
                            self._delay_high_water = max(self._delay_high_water, depth)
                    if drop:
                        self._delay_dropped += 1
                        self._count_drop()
                else:
                    self._publish_and_prefetch(frame, capture_ts)
            except Exception as exc:  # noqa: BLE001 - 单帧异常不应杀死唯一生产者
                logger.warning("共享帧源取帧异常: %s", exc)
                self._count_drop()
                self._stop.wait(self.reconnect_interval_s)
        self._invalidate()
        logger.info("共享帧源停止")

    def _count_drop(self) -> None:
        with self._lock:
            self._dropped_frames += 1
