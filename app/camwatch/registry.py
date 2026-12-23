"""组件注册点：内置实现 + 第三方包 entry_points 扩展点。

第三方无需修改 camwatch 代码即可替换检测器（B2 已接入）等组件：

    # 第三方包的 pyproject.toml
    [project.entry-points."camwatch.components"]
    detector.acme = "acme_camwatch:build_detector"

    # 第三方包中的工厂函数，签名 (settings) -> 组件实例
    def build_detector(settings):
        return MyDetector(...)

    # 本项目 .env
    CAMWATCH_DETECTOR_IMPL=acme

entry_points 名称约定为 `<kind>.<name>`，如 `detector.acme`。
resolve() 先查内置注册表，再查 entry_points；名称为空时使用 default 内置实现。
"""

from __future__ import annotations

import importlib.metadata
from typing import Any, Callable

ENTRY_POINT_GROUP = "camwatch.components"
Factory = Callable[[Any], Any]
_BUILTIN: dict[str, dict[str, Factory]] = {}


def register(kind: str, name: str, factory: Factory) -> None:
    """注册内置组件工厂（大小写不敏感）。"""
    _BUILTIN.setdefault(kind.lower(), {})[name.lower()] = factory


def _entry_points() -> Any:
    try:
        return importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return ()


def available(kind: str) -> list[str]:
    """列出某类组件当前可用的实现名（内置 + 第三方 entry_points）。"""
    k = kind.lower()
    names = set(_BUILTIN.get(k, {}))
    prefix = f"{k}."
    for ep in _entry_points():
        if ep.name.lower().startswith(prefix):
            names.add(ep.name[len(prefix):].lower())
    return sorted(names)


def resolve(kind: str, name: str | None, *, default: str | None = None) -> Factory:
    """返回组件工厂；未找到时抛 LookupError 并列出可用实现。"""
    key = (name or default or "").strip().lower()
    if not key:
        raise LookupError(f"未指定 {kind} 实现，且没有默认值")
    factory = _BUILTIN.get(kind.lower(), {}).get(key)
    if factory is None:
        for ep in _entry_points():
            if ep.name.lower() == f"{kind.lower()}.{key}":
                factory = ep.load()
                break
    if factory is None:
        raise LookupError(
            f"未找到 {kind} 实现 {key!r}；可用: {', '.join(available(kind)) or '无'}。"
            f"第三方包可通过 {ENTRY_POINT_GROUP} 的 {kind}.{key} 注册"
        )
    return factory


def _build_yolo_detector(settings: Any) -> Any:
    """默认检测器：延迟导入 ultralytics，未安装 vision extras 时才报错。"""
    from .vision.detector import YoloDetector

    return YoloDetector(
        settings.yolo_model, settings.yolo_conf, settings.yolo_iou, settings.yolo_device
    )


register("detector", "yolo", _build_yolo_detector)
