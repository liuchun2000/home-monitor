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

单个插件导入或契约校验失败只记录到 ``snapshot()["errors"]`` 并告警，不影响主应用启动。
前端通过 ``GET /api/plugins`` 取清单，对声明了 ``UI`` 的插件动态 ``import()`` 其
``/api/plugins/<name>/ui.js`` 并调用导出的 ``mount(ctx)``。
"""

from __future__ import annotations

import importlib.metadata
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from .. import registry

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "camwatch.routes"
PLUGIN_ROUTE_PREFIX = "/api/plugins/"
UI_ENTRY_SUFFIX = "/ui.js"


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


def _entry_points() -> Any:
    try:
        return importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return ()


def discover_plugin_routes() -> APIRouter:
    """加载所有 ``routes.<name>`` entry_points，返回聚合后的插件路由。

    每个插件挂到 ``/api/plugins/<name>``；不兼容契约或加载失败记入 errors 并跳过。
    调用会刷新模块级快照，``/api/plugins`` 与 ``/api/health`` 读它。
    """
    global _loaded, _errors
    aggregated = APIRouter()
    loaded: list[LoadedPluginRoute] = []
    errors: dict[str, str] = {}
    for ep in _entry_points():
        raw = str(getattr(ep, "name", "") or "")
        if not raw.lower().startswith("routes."):
            continue
        name = raw.split(".", 1)[1].strip().lower()
        if not name:
            continue
        try:
            mod = ep.load()
            router_obj = getattr(mod, "router", None)
            if not isinstance(router_obj, APIRouter):
                raise ValueError("插件路由模块需暴露 router: APIRouter")
            declared = registry.contract_of(mod) or registry.contract_of(router_obj)
            ok, reason = registry.check_contract(declared)
            if not ok:
                raise registry.PluginContractError(f"routes 插件 {name!r} 契约不兼容: {reason}")
            ui = getattr(mod, "UI", None)
            ui_meta = ui if isinstance(ui, dict) else {}
            label = str(ui_meta.get("label") or name)
            hint = str(ui_meta.get("hint") or "")
            aggregated.include_router(
                router_obj,
                prefix=f"{PLUGIN_ROUTE_PREFIX}{name}",
                tags=[f"plugin:{name}"],
            )
            loaded.append(
                LoadedPluginRoute(
                    name=name,
                    label=label,
                    hint=hint,
                    has_ui=bool(ui_meta),
                    contract=declared,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单个插件失败不影响主应用
            errors[name] = str(exc)
            logger.warning("插件路由 %s 加载失败，已跳过: %s", name, exc)
    _loaded, _errors = loaded, errors
    return aggregated
