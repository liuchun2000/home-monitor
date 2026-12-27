"""摄像头云台控制：包内内置实现 + 外部品牌插件的并发扫描与匹配。

包内放默认实现（如 ``dh_camera_control.py`` 提供 ``dahua.default``），
其它品牌/型号可直接新增子模块，或安装第三方包通过 entry_points 注册：

    # 第三方包 pyproject.toml
    [project.entry-points."camwatch.camera_control"]
    hikvision.default = "camwatch_plugin_hikvision:build_driver"
    dahua.sd6a = "camwatch_plugin_dahua_sd:build_driver"

内置驱动与外部 entry_points 用同一套入口名与契约校验；同名时外部实现优先，
不同品牌/型号并发加载、按摄像头分别解析，不使用单一全局实现。

入口名约定 ``<brand>.<key>``：``<key>=default`` 表示品牌默认控制方式，
也可为具体型号标识（由驱动的 ``describe()['models']`` 声明支持的型号）；
单段名（如 ``dh_camera_control``）等价于 ``<name>.default``，
由驱动的 ``describe()['brand']`` / ``supports(ctx)`` 声明适配范围。
宿主按驱动返回的匹配分选择最高者（型号精确匹配优先于品牌默认），
并允许驱动实现 ``supports(ctx) -> int`` 自定义识别规则，因此不同品牌、
不同型号的控制实现可在同一实例中同时工作。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .. import registry as _registry
from ..discovery import onvif_targets_from_pull_url

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "camwatch.camera_control"
# 包内默认实现：入口名 → "模块:工厂"，与外部 entry_points 共用扫描与契约校验
BUILTIN_DRIVERS: dict[str, str] = {
    "dahua.default": "camwatch.camera_control.dh_camera_control:build_driver",
}
# 兼容两种入口命名：<brand>.<key>（如 dahua.default / dahua.sd6a）与单段名（如 dh_camera_control）
ENTRY_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)?$")
# 匹配分：精确型号 > 品牌默认；驱动自定义 supports(ctx) 可返回更高分覆盖。
MODEL_MATCH_SCORE = 100
BRAND_DEFAULT_SCORE = 10

REQUIRED_METHODS = ("describe", "status", "move", "stop")


def normalize_key(value: Any) -> str:
    """归一化品牌/型号用于比较：转小写并去掉空白与常见分隔符，保留中英文和数字。"""
    return re.sub(r"[\s\-_./]+", "", str(value or "").strip().lower())


def split_entry_name(raw: str) -> tuple[str, str]:
    """解析 ``<brand>.<key>`` 或单段名（视为 ``<name>.default``）；非法返回 ("", "")。"""
    name = (raw or "").strip().lower()
    if not ENTRY_NAME_RE.fullmatch(name):
        return "", ""
    if "." not in name:
        return name, "default"
    brand, key = name.split(".", 1)
    return brand, key


@dataclass(frozen=True)
class CameraControlContext:
    """传给控制驱动的只读摄像头上下文。

    ``username`` / ``password`` 从摄像头拉流地址解析，仅供驱动做设备鉴权；
    ``password`` 的 repr 被隐藏，避免异常或调试日志泄漏凭据。
    """

    camera_id: str
    name: str = ""
    pull_url: str = ""
    manufacturer: str = ""
    model: str = ""
    serial_number: str = ""
    firmware_version: str = ""
    hardware_id: str = ""
    xaddr: str = ""
    onvif_targets: tuple[str, ...] = ()
    username: str = ""
    password: str = field(default="", repr=False)

    @classmethod
    def from_camera(cls, camera: Any) -> "CameraControlContext":
        """从宿主 Camera 模型构造上下文；非 RTSP 或无凭据时 ONVIF 目标为空。"""
        info = getattr(camera, "onvif_info", None)
        targets: tuple[str, ...] = ()
        username = password = ""
        try:
            t, username, password = onvif_targets_from_pull_url(getattr(camera, "pull_url", ""))
            targets = tuple(t)
        except ValueError:
            pass
        return cls(
            camera_id=str(getattr(camera, "id", "") or ""),
            name=str(getattr(camera, "name", "") or ""),
            pull_url=str(getattr(camera, "pull_url", "") or ""),
            manufacturer=str(getattr(info, "manufacturer", "") or ""),
            model=str(getattr(info, "model", "") or ""),
            serial_number=str(getattr(info, "serial_number", "") or ""),
            firmware_version=str(getattr(info, "firmware_version", "") or ""),
            hardware_id=str(getattr(info, "hardware_id", "") or ""),
            xaddr=str(getattr(info, "xaddr", "") or ""),
            onvif_targets=targets,
            username=username,
            password=password,
        )


@runtime_checkable
class CameraControlDriver(Protocol):
    """单个品牌/型号的摄像头控制驱动契约。

    必需方法：describe / status / move / stop。
    可选方法：supports(ctx) -> int（自定义匹配分）、preset(ctx, token)、
    home(ctx)、close()；驱动须在 describe()['capabilities'] 中声明可选能力。
    ``move`` 的 pan/tilt 为归一化 [-1, 1]，duration_s=0 表示持续移动直到 stop()，
    正数表示按该秒数移动后自动停止。
    """

    def describe(self) -> dict[str, Any]: ...

    def status(self, ctx: CameraControlContext) -> dict[str, Any]: ...

    def move(
        self, ctx: CameraControlContext, pan: float, tilt: float, *, duration_s: float = 0.0
    ) -> dict[str, Any]: ...

    def stop(self, ctx: CameraControlContext) -> dict[str, Any]: ...


@dataclass
class LoadedControlDriver:
    """一个已发现的驱动入口及其装配结果。"""

    entry_name: str
    brand: str
    key: str
    contract: str | None = None
    instance: CameraControlDriver | None = None
    description: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.entry_name,
            "brand": self.brand,
            "key": self.key,
            "label": str(self.description.get("label") or self.entry_name),
            "models": list(self.description.get("models") or []),
            "capabilities": dict(self.description.get("capabilities") or {}),
            "contract": self.contract,
            "ok": self.instance is not None and not self.error,
            "error": self.error,
        }


def default_score(entry_name: str, description: dict[str, Any], ctx: CameraControlContext) -> int:
    """按品牌别名与型号列表计算默认匹配分；0 表示不适用。"""
    brand, key = split_entry_name(entry_name)
    if not brand:
        return 0
    names = {normalize_key(x) for x in (brand, description.get("brand", "")) if x}
    names.update(normalize_key(x) for x in (description.get("aliases") or []) if x)
    ctx_brand = normalize_key(ctx.manufacturer)
    ctx_model = normalize_key(ctx.model)
    models = {normalize_key(x) for x in (description.get("models") or []) if x}

    if ctx_model and ctx_model in models and (not ctx_brand or ctx_brand in names):
        return MODEL_MATCH_SCORE
    if key == "default" and ctx_brand and ctx_brand in names:
        return BRAND_DEFAULT_SCORE
    return 0


@dataclass(frozen=True)
class _BuiltinEntry:
    """包内默认驱动的加载适配，与外部 entry_points 共用同一校验流程。"""

    name: str
    target: str

    def load(self) -> Any:
        module_name, _attr = self.target.split(":", 1)
        return importlib.import_module(module_name)


class CameraControlRegistry:
    """并发加载包内默认驱动与外部品牌插件，并按摄像头解析最合适的驱动。"""

    def __init__(self) -> None:
        self.drivers: dict[str, LoadedControlDriver] = {}
        self.errors: dict[str, str] = {}

    @staticmethod
    def _external_entry_points() -> list[Any]:
        try:
            return list(importlib.metadata.entry_points(group=ENTRY_POINT_GROUP))
        except Exception:  # noqa: BLE001 - 元数据损坏不应阻断启动
            return []

    @classmethod
    def _entry_points(cls) -> list[Any]:
        entries: dict[str, Any] = {
            name: _BuiltinEntry(name, target) for name, target in BUILTIN_DRIVERS.items()
        }
        for ep in cls._external_entry_points():
            raw = str(getattr(ep, "name", "") or "")
            if not _registry.entry_point_allowed(raw):
                continue
            entries[raw.lower()] = ep  # 外部插件同名时覆盖包内实现
        return [entries[k] for k in sorted(entries)]

    @staticmethod
    def _factory_from_ep(ep: Any) -> Any:
        obj = ep.load()
        if callable(obj) and hasattr(obj, "describe"):
            return obj
        return getattr(obj, "build_driver", None) or (obj if callable(obj) else None)

    def _build(
        self, ep: Any, settings: Any, *, instantiate: bool
    ) -> LoadedControlDriver:
        raw = str(getattr(ep, "name", "") or "")
        brand, key = split_entry_name(raw)
        if not brand:
            raise ValueError(
                f"驱动入口名 {raw!r} 非法：须为 <brand>.<key>（如 dahua.default）或单段名（如 dh_camera_control）"
            )
        mod = ep.load()
        factory = self._factory_from_ep(ep)
        if factory is None:
            raise ValueError(f"驱动入口 {raw!r} 需暴露 build_driver(settings) 或本身为工厂")
        declared = _registry.contract_of(mod) or _registry.contract_of(factory)
        ok, reason = _registry.check_contract(declared)
        if not ok:
            raise _registry.PluginContractError(f"控制驱动 {raw!r} 契约不兼容: {reason}")
        info = LoadedControlDriver(
            entry_name=raw, brand=brand, key=key, contract=declared
        )
        if not instantiate:
            return info
        inst = factory(settings)
        if not all(callable(getattr(inst, m, None)) for m in REQUIRED_METHODS):
            raise ValueError(f"驱动 {raw!r} 缺少必需方法: {', '.join(REQUIRED_METHODS)}")
        desc = inst.describe()
        if not isinstance(desc, dict):
            raise ValueError(f"驱动 {raw!r} 的 describe() 必须返回 dict")
        info.instance = inst
        info.description = desc
        return info

    def discover(self, settings: Any = None, *, instantiate: bool = True) -> None:
        """加载包内默认驱动与外部 entry_points，单个失败或白名单排除只记错。"""
        self.drivers.clear()
        self.errors.clear()
        for ep in self._external_entry_points():
            raw = str(getattr(ep, "name", "") or "")
            if not _registry.entry_point_allowed(raw):
                self.errors[raw] = f"入口 {raw} 被 CAMWATCH_PLUGIN_ALLOWLIST 排除"
                logger.warning("控制驱动入口 %s 被白名单排除，已跳过", raw)
        for ep in self._entry_points():
            raw = str(getattr(ep, "name", "") or "")
            try:
                info = self._build(ep, settings, instantiate=instantiate)
                if instantiate:
                    self.drivers[raw] = info
            except Exception as exc:  # noqa: BLE001 - 单个驱动失败不影响其它品牌
                self.errors[raw] = str(exc)
                logger.warning("控制驱动 %s 加载失败，已跳过: %s", raw, exc)
        if not instantiate:
            return
        for raw in list(self.errors):
            if raw in self.drivers:
                del self.errors[raw]

    def probe(self) -> list[dict[str, Any]]:
        """预检包内与外部驱动入口（不构造实例），供 ``camwatch --check`` 输出。"""
        results: list[dict[str, Any]] = []
        for ep in self._external_entry_points():
            raw = str(getattr(ep, "name", "") or "")
            label = raw or "<unnamed>"
            if not _registry.entry_point_allowed(raw):
                results.append({
                    "label": label, "compatible": False, "contract": None,
                    "reason": f"入口 {label} 被 CAMWATCH_PLUGIN_ALLOWLIST 排除",
                })
        for ep in self._entry_points():
            raw = str(getattr(ep, "name", "") or "")
            label = raw or "<unnamed>"
            try:
                info = self._build(ep, None, instantiate=False)
                results.append({
                    "label": label, "compatible": True,
                    "contract": info.contract, "reason": "",
                })
            except Exception as exc:  # noqa: BLE001 - 预检需如实回报单个驱动失败原因
                results.append({
                    "label": label, "compatible": False, "contract": None,
                    "reason": str(exc),
                })
        return results

    def _score(self, item: LoadedControlDriver, ctx: CameraControlContext) -> int:
        driver = item.instance
        if driver is None:
            return 0
        custom = getattr(driver, "supports", None)
        if callable(custom):
            try:
                val = custom(ctx)
            except Exception as exc:  # noqa: BLE001 - 单个驱动判定异常不影响其它驱动
                logger.debug("控制驱动 %s 的 supports() 异常: %s", item.entry_name, exc)
                return 0
            return int(val) if isinstance(val, (int, bool)) and val > 0 else 0
        return default_score(item.entry_name, item.description, ctx)

    def resolve(
        self, ctx: CameraControlContext
    ) -> tuple[LoadedControlDriver, int] | None:
        """返回匹配分最高的驱动；没有匹配驱动时返回 None。"""
        best: tuple[LoadedControlDriver, int] | None = None
        for item in self.drivers.values():
            score = self._score(item, ctx)
            if score > 0 and (best is None or score > best[1]):
                best = (item, score)
        return best

    def describe(self) -> dict[str, Any]:
        """供 /api/camera-control/drivers 与健康检查使用的驱动清单。"""
        return {
            "drivers": [item.as_dict() for item in self.drivers.values()],
            "errors": dict(self.errors),
        }

    def close(self) -> None:
        for item in self.drivers.values():
            close = getattr(item.instance, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:  # noqa: BLE001 - 关闭单个驱动不阻断其它释放
                    logger.warning("控制驱动 %s 的 close() 失败: %s", item.entry_name, exc)
        self.drivers.clear()
