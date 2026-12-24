"""组件热重载（契约 1.5）：`POST /api/admin/components/reload` 的实现。

流程（L2，仅切换已安装实现/重新扫描 entry_points；升级已加载的第三方包代码仍需重启）：
  1. **预解析 + 深校验 + 构造**所有目标实现（每个成员经契约协商、``validate_component``
     与 ``ComponentGuard`` 包装）；任一失败立即中止，旧组件保持不动（原子回滚语义）；
  2. 原子替换 ``AppState`` / ``Supervisor`` / ``GlobalVlmExecutor`` / ``PolicyNotifier``
     中的组件引用；按 payload ``impls`` 更新 settings 的 ``*_impl`` / ``*_impls``；
  3. 若视觉/门控类组件变化，``Supervisor.rebuild_all()`` 重建 worker（保留运行意图与
     未到期冷却）；
  4. 关闭被替换的旧组件（守卫 ``close()`` 带超时保护）。

整个过程持有 ``Supervisor.component_lock``，与 ``sync()`` / ``rebuild_all()`` 互斥，
避免与按路覆盖或并发热重载交错替换引用。

支持热重载的 kind：detector / vlm / pose / face / face_gate / notify_policy / notifier。
stream / tracker / clip_encoder 通过 `Camera.component_overrides` 按路热生效，或重启进程。
"""

from __future__ import annotations

import logging
from typing import Any

from . import registry
from .failover import FailoverChain
from .guards import guard_component
from .notify import CompositeNotifier, parse_notifier_impls

__all__ = ["GLOBAL_RELOAD_KINDS", "ReloadError", "reload_components"]

logger = logging.getLogger(__name__)

GLOBAL_RELOAD_KINDS: tuple[str, ...] = (
    "detector", "vlm", "pose", "face", "face_gate", "notify_policy", "notifier",
)
_VISION_KINDS = frozenset({"detector", "vlm", "pose", "face", "face_gate"})


class ReloadError(ValueError):
    """热重载失败（参数非法、实现不可用、契约不兼容或构造失败）；旧组件未被修改。"""


def _guard_kwargs(settings: Any) -> dict[str, Any]:
    return {
        "failure_threshold": settings.component_guard_threshold,
        "cooldown_s": settings.component_guard_cooldown_s,
        "close_timeout_s": settings.component_guard_close_timeout_s,
    }


def _build_guarded(kind: str, name: str, settings: Any) -> dict[str, Any]:
    """构造一个带守卫的组件；失败抛 ReloadError（调用方负责关闭已构建成员）。"""
    try:
        raw, declared, resolved = registry.build_component_info(
            kind, name, settings, default=registry.DEFAULT_IMPL[kind]
        )
    except Exception as exc:  # noqa: BLE001 - 统一转 ReloadError
        raise ReloadError(f"{kind} 实现 {name!r} 构造失败: {exc}") from exc
    report = registry.validate_component(
        kind, raw, name=resolved, contract=declared, deep=True
    )
    if not report.ok:
        detail = "；".join(
            f"{i.method or '契约'}: {i.message}" for i in report.issues if i.severity == "error"
        )
        # 契约校验失败也要释放已构造实例，热重载失败不得残留半成品资源。
        close = getattr(raw, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        raise ReloadError(f"{kind} 实现 {resolved!r} 契约结构不兼容: {detail}")
    try:
        guard = guard_component(
            kind, raw, name=resolved, contract=declared, **_guard_kwargs(settings)
        )
    except Exception as exc:  # noqa: BLE001
        # 守卫包装失败走同样的释放路径，两条失败分支的资源处理保持对称。
        close = getattr(raw, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        raise ReloadError(f"{kind} 实现 {resolved!r} 守卫包装失败: {exc}") from exc
    return {
        "comp": guard,
        "resolved": resolved,
        "declared": declared,
        "report": report.as_dict(),
        "source": registry.component_source(kind, resolved),
    }


def _payload_names(kind: str, value: Any) -> list[str]:
    """解析 payload impls 值（字符串可逗号分隔，或字符串列表）。"""
    if isinstance(value, str):
        names = [part.strip().lower() for part in value.split(",") if part.strip()]
    elif isinstance(value, list):
        names = [str(item).strip().lower() for item in value if str(item).strip()]
    else:
        raise ReloadError(f"impls[{kind!r}] 应为字符串或字符串列表")
    if not names:
        raise ReloadError(f"impls[{kind!r}] 不能为空")
    return names


def _single_target(kind: str, built: dict[str, Any], *, has_payload: bool) -> dict[str, Any]:
    return {
        "kind": kind,
        "comp": built["comp"],
        "is_chain": False,
        "has_payload": has_payload,
        "members": [built["resolved"]],
        "contract": built["declared"] or "undeclared",
        "validation": built["report"],
        "source": built["source"],
        "guard_for_health": built["comp"],
        "built": [built],
    }


def _chain_target(kind: str, built_list: list[dict[str, Any]], *, has_payload: bool) -> dict[str, Any]:
    names = [b["resolved"] for b in built_list]
    chain = FailoverChain(kind, [b["comp"] for b in built_list], names)
    return {
        "kind": kind,
        "comp": chain,
        "is_chain": True,
        "has_payload": has_payload,
        "members": names,
        "contract": built_list[0]["declared"] or "undeclared",
        "validation": {
            "kind": kind, "name": ",".join(names), "contract": built_list[0]["declared"],
            "ok": True, "status": "ok", "deep": True, "issues": [],
            "members": [b["report"] for b in built_list],
        },
        "source": {
            "kind": kind, "name": ",".join(names),
            "builtin": all(bool(b["source"].get("builtin")) for b in built_list),
            "module": "", "distribution": "", "version": "",
            "members": [b["source"] for b in built_list],
        },
        "guard_for_health": chain,
        "built": built_list,
    }


def _close_built(built_list: list[dict[str, Any]]) -> None:
    for item in built_list:
        close = getattr(item["comp"], "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - 清理已构建临时组件失败忽略
                pass


def _build_failover_kind(
    kind: str, settings: Any, payload_impl: Any, has_payload: bool
) -> dict[str, Any]:
    names: list[str] = []
    is_chain = False
    if has_payload:
        names = _payload_names(kind, payload_impl)
        is_chain = len(names) > 1 or isinstance(payload_impl, list)
    else:
        configured = registry.parse_component_impls(settings, kind)
        if configured:
            names = configured
            is_chain = True
        else:
            names = [(getattr(settings, f"{kind}_impl", "") or "").strip().lower()]
    built: list[dict[str, Any]] = []
    try:
        for name in names:
            built.append(_build_guarded(kind, name, settings))
    except Exception:
        _close_built(built)
        raise
    if is_chain:
        target = _chain_target(kind, built, has_payload=has_payload)
    else:
        target = _single_target(kind, built[0], has_payload=has_payload)
        # 仅保留第一个守卫（单实现）
        for extra in built[1:]:
            extra["comp"].close()
    return target


def _build_notifier(state: Any, payload_impl: Any, has_payload: bool) -> dict[str, Any]:
    """构造热重载后的通知目标：payload 覆盖优先于配置，单通道直连、多通道广播。

    通知通道是 fan-out 而非 failover：所有成员同时收到事件，单个通道失败不影响其余通道。
    构造失败时用 _close_built 释放已构建成员，调用方在整体替换前负责关闭旧组件。
    """
    settings = state.settings
    names: list[str] = []
    # payload 显式指定实现时覆盖配置；否则读多通道配置，未配置再回退单通道 notifier_impl。
    if has_payload:
        names = _payload_names("notifier", payload_impl)
    else:
        configured = parse_notifier_impls(settings)
        if configured:
            names = configured
        else:
            names = [(settings.notifier_impl or "").strip().lower()]
    built: list[dict[str, Any]] = []
    try:
        for name in names:
            built.append(_build_guarded("notifier", name, settings))
    except Exception:
        # 中途失败时释放已构建的前置成员，避免热重载留下未关闭实例。
        _close_built(built)
        raise
    if len(built) == 1:
        return _single_target("notifier", built[0], has_payload=has_payload)
    members = [b["comp"] for b in built]
    resolved = [b["resolved"] for b in built]
    # 多通道组装为 CompositeNotifier，按配置顺序广播；健康检查以 mode=fanout 呈现。
    comp = CompositeNotifier(members)
    return {
        "kind": "notifier",
        "comp": comp,
        "is_chain": True,
        "has_payload": has_payload,
        "members": resolved,
        "contract": built[0]["declared"] or "undeclared",
        "validation": {
            "kind": "notifier", "name": ",".join(resolved),
            "contract": built[0]["declared"], "ok": True, "status": "ok",
            "deep": True, "issues": [], "members": [b["report"] for b in built],
        },
        "source": {
            "kind": "notifier", "name": ",".join(resolved),
            "builtin": all(bool(b["source"].get("builtin")) for b in built),
            "module": "", "distribution": "", "version": "",
            "members": [b["source"] for b in built],
        },
        "guard_for_health": {
            "kind": "notifier", "mode": "fanout", "name": ",".join(resolved),
            "members": [b["comp"].stats() for b in built],
        },
        "built": built,
    }


def _build_target(state: Any, kind: str, payload_impl: Any, has_payload: bool) -> dict[str, Any]:
    settings = state.settings
    if kind in ("detector", "vlm"):
        return _build_failover_kind(kind, settings, payload_impl, has_payload)
    if kind == "notifier":
        return _build_notifier(state, payload_impl, has_payload)
    if kind in ("pose", "face"):
        enabled = bool(getattr(settings, f"{kind}_enabled", False))
        if not has_payload and not enabled:
            return {"kind": kind, "skip": "disabled"}
    name = _payload_names(kind, payload_impl)[0] if has_payload else ""
    if has_payload and "," in str(payload_impl):
        raise ReloadError(f"{kind} 只支持单实现热重载，收到 {payload_impl!r}")
    built = _build_guarded(kind, name, settings)
    return _single_target(kind, built, has_payload=has_payload)


def _update_settings(state: Any, kind: str, target: dict[str, Any]) -> None:
    s = state.settings
    names = target["members"]
    if kind in ("detector", "vlm"):
        if target["is_chain"]:
            setattr(s, f"{kind}_impls", ",".join(names))
            setattr(s, f"{kind}_impl", "")
        else:
            setattr(s, f"{kind}_impl", names[0])
            setattr(s, f"{kind}_impls", "")
    elif kind == "notifier":
        if len(names) > 1 or target["is_chain"]:
            s.notifier_impls = ",".join(names)
            s.notifier_impl = ""
        else:
            s.notifier_impl = names[0]
            s.notifier_impls = ""
    elif kind in ("pose", "face"):
        if target["has_payload"]:
            setattr(s, f"{kind}_impl", names[0])
            setattr(s, f"{kind}_enabled", True)
    elif kind == "face_gate":
        if target["has_payload"]:
            s.face_gate_impl = names[0]
    elif kind == "notify_policy":
        if target["has_payload"]:
            s.notify_policy_impl = names[0]


def _update_meta(state: Any, kind: str, target: dict[str, Any]) -> None:
    state.effective_impls[kind] = ",".join(target["members"])
    state.component_contracts[kind] = target["contract"]
    state.component_validations[kind] = target["validation"]
    state.component_sources[kind] = target["source"]
    state.component_guards[kind] = target["guard_for_health"]
    state.component_members[kind] = list(target["members"])
    for key in [k for k in state.component_errors if k == kind or k.startswith(f"{kind}:")]:
        state.component_errors.pop(key, None)


def _swap_reference(state: Any, kind: str, target: dict[str, Any]) -> Any:
    """替换状态/监督者/执行器中的组件引用，返回被替换的旧对象（无则 None）。"""
    comp = target["comp"]
    sup = state.supervisor
    if kind == "detector":
        old = state.detector
        state.detector = comp
        sup.detector = comp
        return old
    if kind == "vlm":
        return state.vlm_executor.swap_inner(comp) if state.vlm_executor is not None else None
    if kind == "pose":
        old = state.pose
        state.pose = comp
        sup.pose = comp
        return old
    if kind == "face":
        old = state.face
        state.face = comp
        sup.face = comp
        return old
    if kind == "face_gate":
        old = state.face_gate_policy
        state.face_gate_policy = comp
        sup.face_gate_policy = comp
        return old
    if kind == "notify_policy":
        return state.policy_notifier.swap_engine(comp) if state.policy_notifier else None
    if kind == "notifier":
        return state.policy_notifier.swap_inner(comp) if state.policy_notifier else None
    return None


def _close_old(comp: Any) -> None:
    if comp is None:
        return
    close = getattr(comp, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:  # noqa: BLE001 - 旧组件关闭失败只告警
            logger.warning("关闭被替换的旧组件失败: %s", exc)


def reload_components(
    state: Any, impls: dict[str, Any] | None = None, kinds: list[str] | None = None
) -> dict[str, Any]:
    """原子热重载指定 kind 的组件实现，返回重载报告；失败抛 ReloadError 且状态不变。

    与 ``Supervisor.sync()`` / ``rebuild_all()`` 共用 ``supervisor.component_lock``
    串行化，避免并发 reload 或 reload 与按路覆盖/摄像头配置变更交错替换组件引用。
    """
    with state.supervisor.component_lock:
        return _reload_components_locked(state, impls, kinds)


def _reload_components_locked(
    state: Any, impls: dict[str, Any] | None = None, kinds: list[str] | None = None
) -> dict[str, Any]:
    """持有 ``supervisor.component_lock`` 时执行的热重载主体。"""
    payload = {str(k).strip().lower(): v for k, v in (impls or {}).items()}
    unknown_payload = sorted(set(payload) - set(GLOBAL_RELOAD_KINDS))
    if unknown_payload:
        raise ReloadError(
            f"不支持热重载的 kind: {', '.join(unknown_payload)}；"
            f"可用: {', '.join(GLOBAL_RELOAD_KINDS)}（stream/tracker/clip_encoder 用按路覆盖）"
        )
    requested = [str(k).strip().lower() for k in (kinds or []) if str(k).strip()]
    bad = sorted(set(requested) - set(GLOBAL_RELOAD_KINDS))
    if bad:
        raise ReloadError(
            f"不支持热重载的 kind: {', '.join(bad)}；可用: {', '.join(GLOBAL_RELOAD_KINDS)}"
        )
    targets_kinds = list(dict.fromkeys(requested + list(payload))) or list(GLOBAL_RELOAD_KINDS)
    # 先构建全部目标（失败不留副作用）
    targets: dict[str, dict[str, Any]] = {}
    built_all: list[Any] = []
    try:
        for kind in targets_kinds:
            target = _build_target(state, kind, payload.get(kind), kind in payload)
            if target.get("skip"):
                targets[kind] = target
                continue
            targets[kind] = target
            built_all.append(target["comp"])
    except Exception:
        for comp in built_all:
            _close_old(comp)
        raise
    reloaded: list[str] = []
    skipped: dict[str, str] = {}
    old_components: list[Any] = []
    needs_rebuild = False
    # 替换引用并更新元数据（构造已全部成功）
    for kind, target in targets.items():
        if target.get("skip"):
            skipped[kind] = str(target["skip"])
            continue
        old = _swap_reference(state, kind, target)
        if old is not None:
            old_components.append(old)
        _update_settings(state, kind, target)
        _update_meta(state, kind, target)
        reloaded.append(kind)
        if kind in _VISION_KINDS:
            needs_rebuild = True
    # 重建 worker，再关闭被替换的组件
    workers: dict[str, str] = {}
    if needs_rebuild:
        try:
            workers = state.supervisor.rebuild_all()
        except Exception as exc:  # noqa: BLE001 - worker 重建异常记录但新组件已生效
            logger.warning("组件热重载后重建 worker 失败: %s", exc)
    for old in old_components:
        _close_old(old)
    logger.info("组件热重载完成: reloaded=%s skipped=%s", reloaded, skipped)
    return {
        "ok": True,
        "reloaded": reloaded,
        "skipped": skipped,
        "impls": {kind: state.effective_impls.get(kind) for kind in reloaded},
        "workers": workers,
        "contract_version": registry.CONTRACT_VERSION,
    }
