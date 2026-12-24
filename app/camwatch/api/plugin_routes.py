"""第三方插件 REST 路由挂载与前端面板清单（entry_points 组 ``camwatch.routes``）。

约定（见 docs/PLUGIN_DEVELOPMENT.md §5）：

    # 第三方包 pyproject.toml
    [project.entry-points."camwatch.routes"]
    routes.acme = "acme_camwatch.routes"     # 指向模块，而非对象

    # acme_camwatch/routes.py
    from fastapi import APIRouter

    camwatch_contract = "1.2"                # 可选：声明契约版本，不兼容不挂载
    UI = {"label": "Acme 面板", "hint": "面板说明"}   # 可选：声明前端面板
    router = APIRouter()

    @router.get("/status")
    def status():
        return {"ok": True}

宿主把插件 router 统一挂到 ``/api/plugins/<name>`` 前缀下：插件内部用相对路径（如
``@router.get("/status")``）。固定前缀保证所有插件接口都落在 ``/api`` 下，被现有鉴权
中间件（Cookie + CSRF / Bearer）统一保护，插件无法绕开登录。

单个插件导入或契约校验失败、名字非法/同名冲突、路由越界、UI 与路由不一致或被
``CAMWATCH_PLUGIN_ALLOWLIST`` 排除，只记录到 ``snapshot()["errors"]`` 并告警，跳过该插件，
不影响主应用启动。安全边界：
  - 插件名仅允许 ``[a-z][a-z0-9_-]{0,63}``，所有路由固定挂到 ``/api/plugins/<name>``，
    禁止 ``..``/``.`` 段、反斜杠与重复路径，无法越出自身命名空间；
  - 同名插件（多个 ``routes.<name>`` entry_points）全部拒绝，避免路由/面板互相覆盖；
  - 面板入口固定为 ``/api/plugins/<name>/ui.js``，``UI`` 只能声明 ``label``/``hint``，
    声明 UI 的插件必须自己注册 ``GET /ui.js``；宿主/插件路由受同一鉴权中间件保护。
前端通过 ``GET /api/plugins`` 取清单，对声明了 ``UI`` 的插件动态 ``import()`` 其
``/api/plugins/<name>/ui.js`` 并调用导出的 ``mount(ctx)``。
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from .. import registry

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "camwatch.routes"
PLUGIN_ROUTE_PREFIX = "/api/plugins/"
UI_ENTRY_SUFFIX = "/ui.js"
# 插件名同时用于路由前缀、前端视图 id 与面板入口 URL：严格白名单避免路径遍历/选择器注入。
PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# UI 仅作为导航元数据；入口 URL 由宿主按 name 固定生成，插件不可改写。
UI_ALLOWED_KEYS = frozenset({"label", "hint"})


@dataclass(frozen=True)
class LoadedPluginRoute:
    """已成功挂载的插件路由元信息（供 /api/plugins 与 /api/health 暴露）。"""

    name: str
    label: str
    hint: str
    has_ui: bool
    contract: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "hint": self.hint,
            "ui": self.has_ui,
            "ui_entry": (
                f"{PLUGIN_ROUTE_PREFIX}{self.name}{UI_ENTRY_SUFFIX}" if self.has_ui else None
            ),
            "contract": self.contract,
        }


_loaded: list[LoadedPluginRoute] = []
_errors: dict[str, str] = {}


def snapshot() -> dict[str, Any]:
    """最近一次 discover_plugin_routes() 的结果快照（routes 清单 + 失败原因）。"""
    return {"routes": [p.as_dict() for p in _loaded], "errors": dict(_errors)}


def reset() -> None:
    """清空快照（测试隔离用；正常启动由 discover_plugin_routes 覆盖）。"""
    _loaded.clear()
    _errors.clear()


def _all_entry_points() -> list[Any]:
    """未过滤的 routes entry_points（供来源审计与白名单拒绝原因使用）。"""
    try:
        return list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return []


def _entry_points() -> list[Any]:
    """返回受 ``CAMWATCH_PLUGIN_ALLOWLIST`` 放行的 routes entry_points。"""
    from ..registry import entry_point_allowed

    return [
        ep for ep in _all_entry_points()
        if entry_point_allowed(str(getattr(ep, "name", "") or ""))
    ]


def _normalize_plugin_name(raw: str) -> tuple[str | None, str]:
    """从 entry point 名 ``routes.<name>`` 解析并校验插件名；非法返回显式原因。"""
    if not raw.lower().startswith("routes."):
        return None, ""
    name = raw.split(".", 1)[1].strip().lower()
    if not name:
        return None, f"插件路由入口 {raw!r} 缺少 <name>（约定 routes.<name>）"
    if not PLUGIN_NAME_RE.fullmatch(name):
        return None, (
            f"插件路由名 {name!r} 非法：须以小写字母开头，仅含小写字母/数字/_/-，"
            "长度 1~64（用于路由前缀与前端面板标识，禁止路径遍历/特殊字符）"
        )
    return name, ""


def _validate_router(router_obj: Any, name: str) -> tuple[APIRouter, bool]:
    """校验插件 router 的路径安全边界与路由冲突，返回 (router, 是否提供 GET /ui.js)。

    规则：
      - 必须是 APIRouter 且至少注册一条路由；
      - 每个路径必须以 ``/`` 开头，禁止 ``.`` / ``..`` 段、``//``、反斜杠与控制字符，
        保证固定前缀 ``/api/plugins/<name>`` 不可被越出；
      - 同一 router 内 ``(method, path)`` 不得重复注册（否则后者被静默遮蔽）；
      - ``/ui.js`` 为前端面板保留入口，仅接受 GET 路由（组合后即 ``/api/plugins/<name>/ui.js``）。
    """
    if not isinstance(router_obj, APIRouter):
        raise ValueError("插件路由模块需暴露 router: APIRouter")
    routes = list(getattr(router_obj, "routes", None) or [])
    if not routes:
        raise ValueError(f"插件路由 {name!r} 的 router 未注册任何路由")
    seen: set[tuple[str, str]] = set()
    ui_ready = False
    for route in routes:
        path = str(getattr(route, "path", "") or "")
        if not path.startswith("/"):
            raise ValueError(f"插件路由路径非法（必须以 / 开头）: {path!r}")
        if "\\" in path or "//" in path or any(ord(ch) < 32 for ch in path):
            raise ValueError(f"插件路由路径非法（含越界/控制字符）: {path!r}")
        segments = [seg for seg in path.split("/") if seg]
        if any(seg in (".", "..") for seg in segments):
            raise ValueError(f"插件路由路径越界（禁止 . / .. 段）: {path!r}")
        methods = {str(m).upper() for m in (getattr(route, "methods", None) or {"GET"})}
        for method in sorted(methods):
            key = (method, path)
            if key in seen:
                raise ValueError(f"插件路由冲突：{method} {path} 重复注册")
            seen.add(key)
        if path == UI_ENTRY_SUFFIX and "GET" in methods:
            ui_ready = True
    return router_obj, ui_ready


def _validate_ui(ui: Any, name: str, *, ui_route_ready: bool) -> dict[str, Any]:
    """校验可选 UI 声明并返回元数据；入口 URL 固定由宿主生成，不接受插件自定义。"""
    if ui is None:
        return {}
    if not isinstance(ui, dict):
        raise ValueError("UI 声明必须是 dict（可选键 label / hint）")
    extra = sorted(set(ui.keys()) - UI_ALLOWED_KEYS)
    if extra:
        raise ValueError(
            f"UI 声明含不支持的键 {extra}：仅允许 label / hint；"
            f"面板入口固定为 {PLUGIN_ROUTE_PREFIX}{name}{UI_ENTRY_SUFFIX}，不可由插件改写"
        )
    ui_meta = dict(ui)
    if ui_meta and not ui_route_ready:
        raise ValueError(
            f"插件声明了 UI 但 router 未提供 GET {UI_ENTRY_SUFFIX}（前端固定入口 "
            f"{PLUGIN_ROUTE_PREFIX}{name}{UI_ENTRY_SUFFIX}）；请在该插件 router 注册 GET /ui.js"
        )
    return ui_meta


def _load_plugin_route(name: str, ep: Any) -> tuple[LoadedPluginRoute, APIRouter]:
    """解析并校验单个 ``routes.<name>`` 入口，返回 ``(元信息, router)``；失败抛异常。"""
    mod = ep.load()
    router_obj, ui_route_ready = _validate_router(getattr(mod, "router", None), name)
    declared = registry.contract_of(mod) or registry.contract_of(router_obj)
    ok, reason = registry.check_contract(declared)
    if not ok:
        raise registry.PluginContractError(f"routes 插件 {name!r} 契约不兼容: {reason}")
    ui_meta = _validate_ui(getattr(mod, "UI", None), name, ui_route_ready=ui_route_ready)
    label = str(ui_meta.get("label") or name)
    hint = str(ui_meta.get("hint") or "")
    meta = LoadedPluginRoute(
        name=name, label=label, hint=hint, has_ui=bool(ui_meta), contract=declared
    )
    return meta, router_obj


def probe_plugin_routes() -> list[dict[str, Any]]:
    """预检所有 ``routes.<name>`` 入口（不挂载路由、不刷新快照），供 ``--check`` 输出。

    覆盖白名单、名字合法性、同名冲突、导入、契约、路由越界/冲突与 UI 一致性；
    每项返回 ``label`` / ``compatible`` / ``contract`` / ``reason``。
    """
    from ..registry import entry_point_allowed

    results: list[dict[str, Any]] = []
    groups: dict[str, list[Any]] = {}
    for ep in _all_entry_points():
        raw = str(getattr(ep, "name", "") or "")
        if not raw.lower().startswith("routes."):
            continue
        label = raw or "<unnamed>"
        if not entry_point_allowed(raw):
            results.append({
                "label": label, "compatible": False, "contract": None,
                "reason": f"入口 {label} 被 CAMWATCH_PLUGIN_ALLOWLIST 排除",
            })
            continue
        name, problem = _normalize_plugin_name(raw)
        if name is None:
            results.append({
                "label": label, "compatible": False, "contract": None, "reason": problem,
            })
            continue
        groups.setdefault(name, []).append(ep)
    for name, eps in groups.items():
        label = f"routes.{name}"
        if len(eps) > 1:
            results.append({
                "label": label, "compatible": False, "contract": None,
                "reason": f"插件路由同名冲突：存在 {len(eps)} 个同名入口 routes.{name}",
            })
            continue
        try:
            meta, _router = _load_plugin_route(name, eps[0])
            results.append({
                "label": label, "compatible": True, "contract": meta.contract,
                "reason": "", "has_ui": meta.has_ui,
            })
        except Exception as exc:  # noqa: BLE001 - 预检需如实回报单个插件的失败原因
            results.append({
                "label": label, "compatible": False, "contract": None, "reason": str(exc),
            })
    return results


def discover_plugin_routes() -> APIRouter:
    """加载所有 ``routes.<name>`` entry_points，返回聚合后的插件路由。

    每个插件挂到 ``/api/plugins/<name>``；未列入 ``CAMWATCH_PLUGIN_ALLOWLIST``、名字非法、
    同名冲突、契约不兼容、路由越界/冲突或 UI 与路由不一致时记入 errors 并跳过。调用会
    刷新模块级快照，``/api/plugins`` 与 ``/api/health`` 读它。
    """
    global _loaded, _errors
    aggregated = APIRouter()
    loaded: list[LoadedPluginRoute] = []
    errors: dict[str, str] = {}

    # 白名单在名字规范化/分组前生效：未放行的入口不进入插件系统，也不参与同名冲突判定；
    # 拒绝原因记入 errors 供 /api/health 与 --check 观测。
    from ..registry import entry_point_allowed

    for ep in _all_entry_points():
        raw = str(getattr(ep, "name", "") or "")
        if raw.lower().startswith("routes.") and not entry_point_allowed(raw):
            key = raw or "<unnamed>"
            errors[key] = f"入口 {key} 被 CAMWATCH_PLUGIN_ALLOWLIST 排除"
            logger.warning("插件路由入口 %s 被白名单排除，已跳过", key)

    # 先按规范化名字分组：同名入口（多发行包/重复声明）全部拒绝，避免任一插件抢占
    # /api/plugins/<name> 路由或前端面板；名字非法同样显式记错。
    groups: dict[str, list[Any]] = {}
    for ep in _entry_points():
        raw = str(getattr(ep, "name", "") or "")
        if not raw.lower().startswith("routes."):
            continue
        name, problem = _normalize_plugin_name(raw)
        if name is None:
            key = raw or "<unnamed>"
            errors[key] = problem
            logger.warning("插件路由入口 %s 非法，已跳过: %s", key, problem)
            continue
        groups.setdefault(name, []).append(ep)

    for name, eps in groups.items():
        if len(eps) > 1:
            errors[name] = (
                f"插件路由同名冲突：存在 {len(eps)} 个同名入口 routes.{name}，"
                "为避免路由与前端面板相互覆盖已全部跳过（请卸载或改名其中一个）"
            )
            logger.warning("插件路由名 %s 冲突（%d 个同名入口），已全部跳过", name, len(eps))
            continue
        ep = eps[0]
        try:
            meta, router_obj = _load_plugin_route(name, ep)
            aggregated.include_router(
                router_obj,
                prefix=f"{PLUGIN_ROUTE_PREFIX}{name}",
                tags=[f"plugin:{name}"],
            )
            loaded.append(meta)
        except Exception as exc:  # noqa: BLE001 - 单个插件失败不影响主应用
            errors[name] = str(exc)
            logger.warning("插件路由 %s 加载失败，已跳过: %s", name, exc)
    _loaded, _errors = loaded, errors
    return aggregated
