"""进程内事件总线（D2）与事件订阅扩展点（契约 1.4）。

把「事件落库后要做的事」从单个 ``on_incident`` 回调扩展为可注册多个订阅者：

  - 事件名目前只有 ``"incident"``（payload 为已落库的 ``Incident``）；
  - 订阅者按 ``priority`` 降序、注册顺序执行；派发前对订阅列表做快照，
    允许订阅者在回调中增删订阅；
  - 逐个隔离：任一处理器抛错只记日志，不影响其它处理器，也不影响落库；
  - 同步派发为默认（行为与改造前单回调一致）；``async_mode="queue"`` 时有界队列 +
    单后台线程派发，队列满时丢弃最旧事件并累计 ``dropped``，避免慢订阅者拖住 worker；
  - 不持久化、不跨进程：跨进程总线仍由 MQTT 通知器等组件承担。

第三方订阅扩展点（契约 1.4）：通过 entry_points 组 ``camwatch.events`` 注册，名称约定
``<event>.<name>``（如 ``incident.acme``），入口值指向可调用对象 handler::

    # 第三方包 pyproject.toml
    [project.entry-points."camwatch.events"]
    incident.acme = "acme_camwatch.events:on_incident"

    # acme_camwatch/events.py
    from camwatch.plugins import IncidentView

    camwatch_contract = "1.4"          # 可写在模块或 handler 上（handler 优先）
    camwatch_priority = 50             # 可选，整数，默认 0；越大越先执行

    def on_incident(incident: IncidentView) -> None: ...

宿主内部 ``PolicyNotifier`` 订阅优先级为 100，因此第三方默认在其后收到「已裁决放行」
的事件；声明 ``camwatch_priority > 100`` 可先于通知策略执行。handler 抛异常只记日志，
不影响落库、其它订阅者与通知；同步派发在事件落库链路上执行，处理器应尽快返回，重活
自行转后台线程/队列。导入失败、契约不兼容或非可调用入口只记入错误并跳过。
"""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "EventBus", "Handler", "INCIDENT_EVENT", "MAX_QUEUE_DEFAULT",
    "EVENT_ENTRY_POINT_GROUP", "LoadedEventSubscriber",
    "iter_event_entry_points", "probe_event_subscriber", "discover_event_subscribers",
]

logger = logging.getLogger(__name__)

Handler = Callable[[Any], Any]

INCIDENT_EVENT = "incident"
MAX_QUEUE_DEFAULT = 256
EVENT_ENTRY_POINT_GROUP = "camwatch.events"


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

    def __init__(
        self, *, async_mode: str = "sync", max_queue: int = MAX_QUEUE_DEFAULT,
        handler_warn_s: float = 0.0,
    ) -> None:
        if async_mode not in ("sync", "queue"):
            raise ValueError(f"未知派发模式 {async_mode!r}，可选: sync, queue")
        if max_queue <= 0:
            raise ValueError("max_queue 必须为正整数")
        self._mode = async_mode
        self._max_queue = int(max_queue)
        self._handler_warn_s = max(0.0, float(handler_warn_s))
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._subs: list[_Subscription] = []
        self._seq = 0
        self._closed = False
        self._dropped = 0
        self._handler_calls = 0
        self._handler_errors = 0
        self._handler_time_total_s = 0.0
        self._last_handler_error = ""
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
            started = time.monotonic()
            try:
                sub.handler(payload)
            except Exception as exc:  # noqa: BLE001 - 单个订阅者失败不影响其它订阅者与主链路
                with self._lock:
                    self._handler_errors += 1
                    self._last_handler_error = f"{event}:{_handler_name(sub.handler)}: {exc}"[:300]
                logger.warning(
                    "事件 %s 处理器 %s 失败: %s", event, _handler_name(sub.handler), exc,
                    exc_info=True,
                )
            finally:
                elapsed = max(0.0, time.monotonic() - started)
                with self._lock:
                    self._handler_calls += 1
                    self._handler_time_total_s += elapsed
                if self._handler_warn_s > 0 and elapsed > self._handler_warn_s:
                    logger.warning(
                        "事件 %s 处理器 %s 耗时 %.2fs，超过阈值 %.2fs（同步派发时会拖慢落库链路）",
                        event, _handler_name(sub.handler), elapsed, self._handler_warn_s,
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

    @property
    def mode(self) -> str:
        """派发模式：``sync``（默认，同步调用）或 ``queue``（有界队列 + 后台线程）。"""
        return self._mode

    @property
    def queue_depth(self) -> int:
        """队列模式下当前待派发事件数（同步模式为 0）。"""
        q = self._queue
        return q.qsize() if q is not None else 0

    def stats(self) -> dict[str, Any]:
        """运行态快照（供 /api/health 暴露总线模式、积压、丢弃与处理器错误/耗时）。"""
        with self._lock:
            sub_count = len(self._subs)
            calls = self._handler_calls
            return {
                "mode": self._mode,
                "max_queue": self._max_queue,
                "subscribers": sub_count,
                "queue_depth": self.queue_depth,
                "dropped": self._dropped,
                "handler_warn_s": self._handler_warn_s,
                "handler_calls": calls,
                "handler_errors": self._handler_errors,
                "handler_time_total_s": round(self._handler_time_total_s, 4),
                "avg_handler_ms": round(
                    (self._handler_time_total_s / calls) * 1000.0, 2
                ) if calls else 0.0,
                "last_handler_error": self._last_handler_error,
                "closed": self._closed,
            }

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


# ----------------------------------------------------------------- 事件订阅扩展点（1.4）
@dataclass(frozen=True)
class LoadedEventSubscriber:
    """已订阅成功的第三方事件处理器元信息（供 /api/health 暴露，不含 handler 本体）。"""

    event: str
    name: str
    priority: int
    contract: str | None

    @property
    def label(self) -> str:
        return f"{self.event}.{self.name}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "name": self.name,
            "label": self.label,
            "priority": self.priority,
            "contract": self.contract or "undeclared",
        }


def iter_event_entry_points() -> list[Any]:
    """返回 ``camwatch.events`` 组的 entry_points 列表（已应用插件白名单）。

    元数据损坏时宽容返回空列表；``CAMWATCH_PLUGIN_ALLOWLIST`` 非空时仅放行
    匹配的 ``<event>.<name>`` 入口（与 ``camwatch.components`` 共用白名单）。
    """
    from .registry import entry_point_allowed

    try:
        eps = list(importlib.metadata.entry_points(group=EVENT_ENTRY_POINT_GROUP))
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动/自检
        return []
    return [ep for ep in eps if entry_point_allowed(str(getattr(ep, "name", "") or ""))]


def _split_entry_point_name(raw: str) -> tuple[str, str] | None:
    """解析 ``<event>.<name>``；缺段或为空返回 None。"""
    if "." not in raw:
        return None
    event, name = raw.split(".", 1)
    event, name = event.strip().lower(), name.strip().lower()
    if not event or not name:
        return None
    return event, name


def _contract_of_handler(handler: Any) -> str | None:
    """读取 handler 或 handler 所在模块上的 ``camwatch_contract``（handler 优先）。"""
    from . import registry

    declared = registry.contract_of(handler)
    if declared is not None:
        return declared
    module = sys.modules.get(getattr(handler, "__module__", "") or "")
    if module is None:
        module = inspect.getmodule(handler)
    return registry.contract_of(module) if module is not None else None


def _priority_of_handler(handler: Any, label: str) -> int:
    """读取 ``camwatch_priority`` 整数；非整数（含 bool）告警并按 0 处理。"""
    raw = getattr(handler, "camwatch_priority", 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        logger.warning(
            "事件订阅 %s 的 camwatch_priority 应为整数（实际 %r），按 0 处理", label, raw
        )
        return 0
    return raw


def _load_event_subscriber(ep: Any) -> tuple[dict[str, Any], Handler | None]:
    """解析并校验单个事件订阅 entry point，返回 ``(信息, handler 或 None)``。"""
    raw = str(getattr(ep, "name", "") or "")
    parts = _split_entry_point_name(raw)
    if parts is None:
        return (
            {"label": raw or "<unnamed>", "event": "", "name": raw, "priority": 0,
             "contract": None, "compatible": False,
             "reason": f"entry point 名 {raw!r} 应为 <event>.<name>，如 incident.acme"},
            None,
        )
    event, name = parts
    label = f"{event}.{name}"
    info: dict[str, Any] = {
        "label": label, "event": event, "name": name, "priority": 0,
        "contract": None, "compatible": True, "reason": "",
    }
    try:
        handler = ep.load()
    except Exception as exc:  # noqa: BLE001 - 单个插件加载失败不影响宿主与其它订阅者
        info.update(compatible=False, reason=f"加载失败: {exc}")
        return info, None
    if not callable(handler):
        info.update(
            compatible=False,
            reason=f"入口值须为可调用对象 handler(payload)，实际为 {type(handler).__name__}",
        )
        return info, None
    from . import registry

    declared = _contract_of_handler(handler)
    ok, reason = registry.check_contract(declared)
    info.update(contract=declared, priority=_priority_of_handler(handler, label))
    if not ok:
        info.update(compatible=False, reason=f"契约不兼容: {reason}")
        return info, None
    info["reason"] = reason
    return info, handler


def probe_event_subscriber(ep: Any) -> dict[str, Any]:
    """预检单个事件订阅 entry point（解析、可调用性与契约校验，不订阅、不执行 handler）。

    返回字段：``label`` / ``event`` / ``name`` / ``priority`` / ``contract`` /
    ``compatible`` / ``reason``（供 ``camwatch --check`` 输出与测试断言）。
    """
    info, _handler = _load_event_subscriber(ep)
    return info


def discover_event_subscribers(bus: EventBus) -> tuple[list[LoadedEventSubscriber], dict[str, str]]:
    """加载 ``camwatch.events`` entry_points 并订阅到总线。

    返回 ``(已订阅元信息列表, 错误字典)``；错误键为完整的 ``<event>.<name>``。
    单个插件导入失败、契约不兼容或入口非可调用时只记错并跳过，不影响其它订阅者；
    未声明契约在 1.x 期间按兼容处理并告警（与组件扩展点口径一致）。
    """
    loaded: list[LoadedEventSubscriber] = []
    errors: dict[str, str] = {}
    for ep in iter_event_entry_points():
        info, handler = _load_event_subscriber(ep)
        label = str(info["label"])
        if handler is None:
            errors[label] = str(info["reason"])
            logger.warning("事件订阅 %s 不可用，已跳过: %s", label, info["reason"])
            continue
        if info["contract"] is None:
            logger.warning(
                "事件订阅 %s 未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）", label
            )
        try:
            bus.subscribe(str(info["event"]), handler, priority=int(info["priority"]))
        except Exception as exc:  # noqa: BLE001 - 订阅参数异常不应阻断主链路
            errors[label] = f"订阅失败: {exc}"
            logger.warning("事件订阅 %s 订阅失败，已跳过: %s", label, exc)
            continue
        loaded.append(
            LoadedEventSubscriber(
                event=str(info["event"]),
                name=str(info["name"]),
                priority=int(info["priority"]),
                contract=info["contract"],
            )
        )
    loaded.sort(key=lambda sub: (sub.event, sub.name))
    return loaded, errors
