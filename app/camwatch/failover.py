"""故障转移链（契约 1.5）：同一类组件的多实现按顺序 failover。

与 ``CompositeNotifier``（fan-out，每个成员都执行）不同，``FailoverChain`` 是
``主实现 → 备用实现 → ...`` 的有序链：

  - 主实现抛异常、返回值违约或熔断打开时，自动切到下一个实现；
  - 成员通常是 ``ComponentGuard``：链使用 ``call_checked``，熔断打开时成员抛
    ``circuit_open`` 而不是返回安全默认值，保证链能继续尝试备用实现；
  - 全部成员失败时抛 ``ComponentGuardError(code="failover_exhausted")``，由宿主既有
    降级路径兜底；
  - 非调用属性透明代理到第一个成员（如 ``frame_limit``）；``stats()`` 暴露每个成员的
    守卫状态、当前活跃成员与切换次数，供 ``/api/health`` 展示。

当前装配用于 ``vlm`` 与 ``detector`` 的 ``CAMWATCH_<KIND>_IMPLS`` 配置。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from .guards import ComponentGuard, ComponentGuardError

__all__ = ["FailoverChain"]

logger = logging.getLogger(__name__)


class FailoverChain:
    """有序故障转移代理：成员按配置顺序尝试，实现与单组件相同的协议方法。"""

    def __init__(self, kind: str, members: list[Any], names: list[str] | None = None) -> None:
        if not members:
            raise ValueError("FailoverChain 至少需要一个成员实现")
        self.kind = kind.lower()
        self.members: list[Any] = list(members)
        labels: list[str] = []
        for idx, member in enumerate(self.members):
            if names is not None and idx < len(names):
                labels.append(str(names[idx]))
            else:
                labels.append(str(getattr(member, "name", type(member).__name__)))
        self.names = labels
        self._lock = threading.RLock()
        self._active = self.names[0]
        self._failovers = 0
        self._last_error = ""
        self._last_error_at = 0.0

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        first = self.members[0]
        attr = getattr(first, name)
        if not callable(attr):
            return attr

        def _call(*args: Any, **kwargs: Any) -> Any:
            return self._invoke(name, *args, **kwargs)

        _call.__name__ = name
        return _call

    def _invoke(self, method: str, *args: Any, **kwargs: Any) -> Any:
        errors: list[str] = []
        for member, name in zip(self.members, self.names):
            try:
                if isinstance(member, ComponentGuard):
                    value = member.call_checked(method, *args, **kwargs)
                else:
                    fn = getattr(member, method)
                    value = fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 主实现失败切换到下一个
                message = str(exc)
                errors.append(f"{name}: {message}")
                with self._lock:
                    self._last_error = f"{name}.{method}: {message}"[:300]
                    self._last_error_at = time.time()
                logger.warning(
                    "%s 实现 %s 调用 %s() 失败，尝试下一个实现: %s",
                    self.kind, name, method, message,
                )
                continue
            with self._lock:
                if self._active != name:
                    self._active = name
                    self._failovers += 1
                    logger.info("%s failover 切到实现 %s", self.kind, name)
            return value
        message = "；".join(errors) or "没有可用实现"
        with self._lock:
            self._last_error = message[:300]
            self._last_error_at = time.time()
        raise ComponentGuardError(
            self.kind, method, f"所有实现均失败: {message}", code="failover_exhausted"
        )

    def close(self) -> None:
        """关闭全部成员（逐个隔离，异常不影响其余成员）。"""
        for member in self.members:
            close = getattr(member, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:  # noqa: BLE001 - 关闭阶段逐个隔离
                    logger.warning("%s 成员 close() 失败: %s", self.kind, exc)

    def stats(self) -> dict[str, Any]:
        """故障转移运行态快照（含每个成员守卫统计）。"""
        members: list[dict[str, Any]] = []
        for member in self.members:
            stats = getattr(member, "stats", None)
            if callable(stats):
                try:
                    members.append(dict(stats()))
                    continue
                except Exception:  # noqa: BLE001
                    pass
            members.append({"name": str(getattr(member, "name", type(member).__name__))})
        with self._lock:
            return {
                "kind": self.kind,
                "name": ",".join(self.names),
                "mode": "failover",
                "active": self._active,
                "failovers": self._failovers,
                "last_error": self._last_error,
                "last_error_at": self._last_error_at,
                "members": members,
            }
