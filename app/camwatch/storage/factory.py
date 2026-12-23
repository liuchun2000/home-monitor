"""存储后端装配与协议校验（D1 注入点）。

宿主装配（``api.bootstrap.build_state``）不再直接实例化 SQLite ``Database``，
而是：

  - 生产路径经 ``build_storage(settings)`` 按 ``CAMWATCH_STORAGE_BACKEND`` 选择后端；
  - 测试/嵌入路径由调用方直接注入 ``Storage`` 实现（``build_state(s, db=...)`` /
    ``create_app(s, db=...)``），注入实例同样经过 ``validate_storage`` 校验。

当前内置后端只有 ``sqlite``；未知后端名显式报错，不静默降级。
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Callable
from typing import Any

from .protocols import Storage
from .sqlite import SCHEMA_VERSION, Database

__all__ = [
    "StorageConfigError", "available_backends", "build_storage",
    "storage_methods", "storage_problems", "validate_storage", "SCHEMA_VERSION",
]


class StorageConfigError(ValueError):
    """存储后端配置或实现不符合 ``Storage`` 协议。"""


# typing._get_protocol_attrs 属私有 API，与 contracts.contract_methods 同样单点使用；
# 缺失时退回 __mro__ 扫描。
_get_protocol_attrs = getattr(typing, "_get_protocol_attrs", None)


def storage_methods() -> tuple[str, ...]:
    """``Storage`` 协议要求实现的公开方法名（排序后返回）。"""
    attrs: set[str] = set(_get_protocol_attrs(Storage)) if _get_protocol_attrs is not None else set()
    for base in reversed(Storage.__mro__):
        attrs.update(name for name in base.__dict__ if not name.startswith("_"))
    return tuple(sorted(name for name in attrs if not name.startswith("_")))


def _signature_problem(proto_method: Any, impl_method: Any) -> str | None:
    """按协议签名构造一次调用形状，检查实现是否能绑定；无法内省时宽容放行。"""
    try:
        proto_sig = inspect.signature(proto_method)
        impl_sig = inspect.signature(impl_method)
    except (TypeError, ValueError):
        return None
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for param in proto_sig.parameters.values():
        if param.name == "self":
            continue
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD):
            args.append(None)
        elif param.kind is param.KEYWORD_ONLY:
            kwargs[param.name] = None
    try:
        impl_sig.bind(*args, **kwargs)
    except TypeError as exc:
        return str(exc)
    return None


def storage_problems(db: Any) -> list[str]:
    """返回实现不满足 ``Storage`` 协议的问题列表；空列表表示通过。"""
    problems: list[str] = []
    for name in storage_methods():
        member = getattr(db, name, None)
        if member is None or not callable(member):
            problems.append(f"{name}: 缺失或不可调用")
            continue
        problem = _signature_problem(getattr(Storage, name), member)
        if problem is not None:
            problems.append(f"{name}: 签名不兼容（{problem}）")
    return problems


def validate_storage(db: Any) -> None:
    """校验实例是否满足 ``Storage`` 协议，不满足时抛出 ``StorageConfigError``。"""
    problems = storage_problems(db)
    if problems:
        head = "；".join(problems[:5])
        more = f"（共 {len(problems)} 项）" if len(problems) > 5 else ""
        raise StorageConfigError(
            f"存储实现不满足 Storage 协议: {head}{more}"
        )


def _build_sqlite(settings: Any) -> Storage:
    return Database(str(settings.db_path))


_BACKENDS: dict[str, Callable[[Any], Storage]] = {
    "sqlite": _build_sqlite,
}


def available_backends() -> list[str]:
    """当前可选存储后端名（排序）。"""
    return sorted(_BACKENDS)


def build_storage(settings: Any) -> Storage:
    """按 ``settings.storage_backend`` 构造并校验存储实现（默认 sqlite）。"""
    backend = (getattr(settings, "storage_backend", "") or "sqlite").strip().lower()
    factory = _BACKENDS.get(backend)
    if factory is None:
        raise StorageConfigError(
            f"未知存储后端 {backend!r}，可选: {', '.join(available_backends())}"
        )
    db = factory(settings)
    try:
        validate_storage(db)
    except Exception:
        close = getattr(db, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - 校验失败后清理失败不掩盖原异常
                pass
        raise
    return db
