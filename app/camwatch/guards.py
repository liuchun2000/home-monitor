"""组件守卫代理（契约 1.5）：异常归一化、返回值校验、失败计数与熔断。

信任模型：插件仍与宿主同进程运行（「可信插件 + 守卫/熔断软隔离」），守卫不是安全
沙箱，而是把坏插件的故障限制在可观测、可降级的范围内：

  - **异常归一化**：组件抛出的任意异常统一包装成 ``ComponentGuardError``（保留原异常
    为 ``__cause__``），宿主调用点的既有 try/except 继续兜底；
  - **返回值校验**：每个方法返回后按 ``camwatch.validation.validate_return`` 做轻量
    duck-typing 校验；明显不符契约的返回值计为违约失败，不让坏结果进入管道；
  - **失败计数 + 熔断**：连续失败达到阈值即打开熔断（``open``），冷却期内直接返回
    安全默认值（见 ``validation.safe_default_for``，不抛异常、不误报）；冷却后半开
    放行一次探测，成功则恢复（``closed``），失败则重新打开；
  - **close() 超时保护**：在守护线程中调用内层 ``close()`` 并等待有限时间，超时只
    告警不阻塞关停（Python 无法安全强杀卡死线程，这里只记录不放行阻塞）。

``stats()`` 提供给 ``/api/health``：状态、连续/累计失败、返回值违约次数、最近错误
与熔断时间。守卫属性读取/赋值透明代理到内层组件（``stream.health`` 属性、
``_tune_stream`` 设置参数、私有属性访问都能照常工作）。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from .validation import safe_default_for, validate_return

__all__ = ["ComponentGuardError", "ComponentGuard", "guard_component"]

logger = logging.getLogger(__name__)

_INTERNAL_ATTRS = frozenset({
    "kind", "name", "contract", "inner", "_inner", "_lock", "_state", "_failures",
    "_total_failures", "_violations", "_successes", "_rejected", "_last_error",
    "_last_error_method", "_last_error_at", "_opened_at", "_failure_threshold",
    "_cooldown_s", "_close_timeout_s", "_clock", "_validate_returns", "_closed",
    "_closed_result",
})


class ComponentGuardError(RuntimeError):
    """组件调用失败（异常或返回值违约）的统一归一化错误。"""

    def __init__(
        self, kind: str, method: str, message: str, *, code: str = "exception",
        original: Exception | None = None,
    ) -> None:
        super().__init__(f"{kind}.{method}: {message}")
        self.kind = kind
        self.method = method
        self.code = code
        self.original = original


class ComponentGuard:
    """组件代理：所有方法调用经统一守卫，属性访问/赋值透明代理到内层组件。"""

    kind: str
    name: str
    contract: str | None
    _inner: Any
    _lock: threading.RLock
    _state: str
    _failures: int
    _total_failures: int
    _violations: int
    _successes: int
    _rejected: int
    _last_error: str
    _last_error_method: str
    _last_error_at: float
    _opened_at: float
    _failure_threshold: int
    _cooldown_s: float
    _close_timeout_s: float
    _clock: Callable[[], float]
    _validate_returns: bool
    _closed: bool
    _closed_result: str | None

    def __init__(
        self,
        kind: str,
        inner: Any,
        *,
        name: str = "",
        contract: str | None = None,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        close_timeout_s: float = 2.0,
        clock: Callable[[], float] | None = None,
        validate_returns: bool = True,
    ) -> None:
        if inner is None:
            raise ValueError("ComponentGuard 不能包裹 None")
        object.__setattr__(self, "kind", kind.lower())
        object.__setattr__(self, "name", name or type(inner).__name__)
        object.__setattr__(self, "contract", contract)
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_state", "closed")
        object.__setattr__(self, "_failures", 0)
        object.__setattr__(self, "_total_failures", 0)
        object.__setattr__(self, "_violations", 0)
        object.__setattr__(self, "_successes", 0)
        object.__setattr__(self, "_rejected", 0)
        object.__setattr__(self, "_last_error", "")
        object.__setattr__(self, "_last_error_method", "")
        object.__setattr__(self, "_last_error_at", 0.0)
        object.__setattr__(self, "_opened_at", 0.0)
        object.__setattr__(self, "_failure_threshold", max(1, int(failure_threshold)))
        object.__setattr__(self, "_cooldown_s", max(0.0, float(cooldown_s)))
        object.__setattr__(self, "_close_timeout_s", max(0.1, float(close_timeout_s)))
        object.__setattr__(self, "_clock", clock or time.monotonic)
        object.__setattr__(self, "_validate_returns", bool(validate_returns))
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_closed_result", None)

    # ------------------------------------------------------------- 属性代理
    @property
    def inner(self) -> Any:
        return self._inner

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        attr = getattr(inner, name)
        if callable(attr):
            def _guarded_call(*args: Any, **kwargs: Any) -> Any:
                return self._invoke(name, *args, **kwargs)

            _guarded_call.__name__ = name
            _guarded_call.__qualname__ = f"{type(self).__name__}.{name}"
            return _guarded_call
        return attr

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _INTERNAL_ATTRS or name.startswith("_") or "_inner" not in self.__dict__:
            object.__setattr__(self, name, value)
            return
        inner = object.__getattribute__(self, "_inner")
        try:
            setattr(inner, name, value)
        except Exception:  # noqa: BLE001 - 只读内层属性时退回挂在守卫自身
            object.__setattr__(self, name, value)

    def __repr__(self) -> str:
        return (
            f"ComponentGuard(kind={self.kind!r}, name={self.name!r}, "
            f"state={self._state!r}, inner={type(self._inner).__name__})"
        )

    # ------------------------------------------------------------- 调用守卫
    def _invoke(
        self, method: str, *args: Any, raise_on_open: bool = False, **kwargs: Any
    ) -> Any:
        if not self._allow_call(raise_if_open=raise_on_open):
            return safe_default_for(self.kind, method)
        try:
            raw = getattr(self._inner, method)
            value = raw(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 统一归一化并计数
            self._record_failure(method, str(exc), violation=False)
            raise ComponentGuardError(
                self.kind, method, str(exc), code="exception", original=exc
            ) from exc
        if self._validate_returns:
            problem = validate_return(self.kind, method, value)
            if problem is not None:
                self._record_failure(method, problem, violation=True)
                raise ComponentGuardError(
                    self.kind, method, f"返回值不符合契约: {problem}", code="return_contract"
                )
        self._record_success()
        return value

    def _allow_call(self, *, raise_if_open: bool = False) -> bool:
        """检查熔断状态：closed 放行；open 冷却内拒绝（安全默认值）；冷却后半开。

        ``raise_if_open=True`` 供 ``FailoverChain`` 使用：熔断打开时不返回安全默认值，
        而是抛 ``ComponentGuardError(code="circuit_open")`` 让链切换到下一个实现。
        """
        now = self._clock()
        with self._lock:
            if self._state == "open":
                if now - self._opened_at < self._cooldown_s:
                    self._rejected += 1
                    if raise_if_open:
                        raise ComponentGuardError(
                            self.kind, "call", "熔断打开（冷却中）", code="circuit_open"
                        )
                    return False
                self._state = "half_open"
            return True

    def call_checked(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """与普通方法调用相同，但熔断打开时抛异常而非返回安全默认值（failover 用）。"""
        return self._invoke(method, *args, raise_on_open=True, **kwargs)

    def _record_failure(self, method: str, message: str, *, violation: bool) -> None:
        now = self._clock()
        with self._lock:
            self._failures += 1
            self._total_failures += 1
            if violation:
                self._violations += 1
            self._last_error = message[:300]
            self._last_error_method = method
            self._last_error_at = time.time()
            if self._state == "half_open" or self._failures >= self._failure_threshold:
                if self._state != "open":
                    logger.warning(
                        "组件 %s[%s] 连续失败 %d 次，熔断打开 %.0fs（最后错误 %s.%s: %s）",
                        self.kind, self.name, self._failures, self._cooldown_s,
                        self.kind, method, message[:160],
                    )
                self._state = "open"
                self._opened_at = now

    def _record_success(self) -> None:
        with self._lock:
            self._successes += 1
            if self._state != "closed":
                self._state = "closed"
                self._opened_at = 0.0
            self._failures = 0

    # ------------------------------------------------------------- close / 观测
    def close(self) -> None:
        """调用内层可选 ``close()``，带超时保护与异常隔离；幂等。"""
        if self._closed:
            return
        self._closed = True
        raw_close = getattr(self._inner, "close", None)
        if not callable(raw_close):
            return
        done = threading.Event()

        def _run() -> None:
            try:
                raw_close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败只告警
                logger.warning("组件 %s[%s] close() 失败: %s", self.kind, self.name, exc)
            finally:
                done.set()

        thread = threading.Thread(
            target=_run, name=f"guard-close-{self.kind}", daemon=True
        )
        thread.start()
        if not done.wait(self._close_timeout_s):
            logger.warning(
                "组件 %s[%s] close() 超过 %.1fs 未返回，已放弃等待（后台线程保留）",
                self.kind, self.name, self._close_timeout_s,
            )
            self._closed_result = "timeout"
        else:
            self._closed_result = "ok"

    def stats(self) -> dict[str, Any]:
        """守卫运行态快照（健康接口/检查输出用，不含内层对象）。"""
        with self._lock:
            return {
                "kind": self.kind,
                "name": self.name,
                "contract": self.contract or "undeclared",
                "inner_type": type(self._inner).__name__,
                "state": self._state,
                "failures": self._total_failures,
                "consecutive_failures": self._failures,
                "successes": self._successes,
                "violations": self._violations,
                "rejected": self._rejected,
                "last_error": self._last_error,
                "last_error_method": self._last_error_method,
                "last_error_at": self._last_error_at,
                "opened_at": self._opened_at,
                "closed": self._closed,
                "close_result": self._closed_result,
            }


def guard_component(
    kind: str, comp: Any, *, name: str = "", contract: str | None = None,
    failure_threshold: int = 3, cooldown_s: float = 30.0, close_timeout_s: float = 2.0,
) -> ComponentGuard:
    """把组件包装为守卫代理；``ComponentGuard`` 已幂等返回自身（避免双重包装）。"""
    if isinstance(comp, ComponentGuard):
        return comp
    return ComponentGuard(
        kind, comp, name=name, contract=contract,
        failure_threshold=failure_threshold, cooldown_s=cooldown_s,
        close_timeout_s=close_timeout_s,
    )
