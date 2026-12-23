"""进程内事件总线（D2）。

把「事件落库后要做的事」从单个 ``on_incident`` 回调扩展为可注册多个订阅者：

  - 事件名目前只有 ``"incident"``（payload 为已落库的 ``Incident``）；
  - 订阅者按 ``priority`` 降序、注册顺序执行；派发前对订阅列表做快照，
    允许订阅者在回调中增删订阅；
  - 逐个隔离：任一处理器抛错只记日志，不影响其它处理器，也不影响落库；
  - 同步派发为默认（行为与改造前单回调一致）；``async_mode="queue"`` 时有界队列 +
    单后台线程派发，队列满时丢弃最旧事件并累计 ``dropped``，避免慢订阅者拖住 worker；
  - 不持久化、不跨进程：跨进程总线仍由 MQTT 通知器等组件承担。
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["EventBus", "Handler", "INCIDENT_EVENT", "MAX_QUEUE_DEFAULT"]

logger = logging.getLogger(__name__)

Handler = Callable[[Any], Any]

INCIDENT_EVENT = "incident"
MAX_QUEUE_DEFAULT = 256


@dataclass(frozen=True)
class _Subscription:
    event: str
    seq: int
    priority: int
    handler: Handler


def _handler_name(handler: Handler) -> str:
    return getattr(handler, "__qualname__", None) or repr(handler)


class EventBus:
    """轻量进程内事件总线：``subscribe`` 注册，``emit`` / ``emit_incident`` 派发。"""

    def __init__(self, *, async_mode: str = "sync", max_queue: int = MAX_QUEUE_DEFAULT) -> None:
        if async_mode not in ("sync", "queue"):
            raise ValueError(f"未知派发模式 {async_mode!r}，可选: sync, queue")
        if max_queue <= 0:
            raise ValueError("max_queue 必须为正整数")
        self._mode = async_mode
        self._max_queue = int(max_queue)
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._subs: list[_Subscription] = []
        self._seq = 0
        self._closed = False
        self._dropped = 0
        self._queue: queue.Queue[tuple[str, Any] | None] | None = None
        self._worker: threading.Thread | None = None

    # ------------------------------------------------------------- 订阅管理
    def subscribe(
        self, event: str, handler: Handler, *, priority: int = 0
    ) -> Callable[[], None]:
        """注册处理器并返回幂等的取消函数；``priority`` 越大越先执行。"""
        if not callable(handler):
            raise TypeError("handler 必须可调用")
        with self._lock:
            if self._closed:
                raise RuntimeError("EventBus 已关闭")
            self._seq += 1
            sub = _Subscription(event=event, seq=self._seq, priority=int(priority), handler=handler)
            self._subs.append(sub)

        removed = False

        def unsubscribe() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            with self._lock:
                try:
                    self._subs.remove(sub)
                except ValueError:
                    pass

        return unsubscribe

    # ------------------------------------------------------------- 派发
    def emit(self, event: str, payload: Any) -> None:
        """派发事件；同步模式直接调用订阅者，队列模式入队后立即返回。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("EventBus 已关闭")
        if self._mode == "sync":
            self._dispatch(event, payload)
            return
        self._ensure_worker()
        assert self._queue is not None
        with self._send_lock:
            while True:
                try:
                    self._queue.put_nowait((event, payload))
                    return
                except queue.Full:
                    # 丢弃最旧事件，给新事件让位；慢订阅者不应无限积压内存
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        continue
                    with self._lock:
                        self._dropped += 1

    def emit_incident(self, incident: Any) -> None:
        """``on_incident`` 回调签名适配：派发 ``"incident"`` 事件。"""
        self.emit(INCIDENT_EVENT, incident)

    def _dispatch(self, event: str, payload: Any) -> None:
        with self._lock:
            subs = sorted(
                (s for s in self._subs if s.event == event),
                key=lambda s: (-s.priority, s.seq),
            )
        for sub in subs:
            try:
                sub.handler(payload)
            except Exception as exc:  # noqa: BLE001 - 单个订阅者失败不影响其它订阅者与主链路
                logger.warning(
                    "事件 %s 处理器 %s 失败: %s", event, _handler_name(sub.handler), exc,
                    exc_info=True,
                )

    # ------------------------------------------------------------- 队列模式
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("EventBus 已关闭")
            if self._worker is not None:
                return
            self._queue = queue.Queue(maxsize=self._max_queue)
            self._worker = threading.Thread(
                target=self._drain, name="camwatch-events", daemon=True
            )
            self._worker.start()

    def _drain(self) -> None:
        q = self._queue
        assert q is not None
        while True:
            item = q.get()
            try:
                if item is None:
                    return
                event, payload = item
                self._dispatch(event, payload)
            finally:
                q.task_done()

    @property
    def dropped(self) -> int:
        """队列模式下因队列满被丢弃的最旧事件数。"""
        with self._lock:
            return self._dropped

    def close(self) -> None:
        """关闭总线：队列模式排空已入队事件后停止后台线程；幂等。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
            q = self._queue
        if self._mode == "queue" and worker is not None and q is not None:
            with self._send_lock:
                q.put(None)
            worker.join()
        with self._lock:
            self._worker = None
