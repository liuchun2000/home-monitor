"""插件配置命名空间：``CAMWATCH_PLUGIN_<NAME>_<KEY>``。

宿主配置（``Settings``）是固定字段的聚合模型，插件无法往里加字段；本模块给第三方
插件一个统一、可发现、可文档化的配置入口：

    from camwatch.plugins import plugin_config

    cfg = plugin_config("acme")            # 也可用 settings.plugin("acme")
    out = cfg.get("out_path", "")          # 读 CAMWATCH_PLUGIN_ACME_OUT_PATH
    timeout = cfg.get_float("timeout_s", 3.0)

约定：
  - 插件名与配置键都会归一化：转大写，非字母数字字符替换为下划线；
  - 默认每次读取都实时查环境变量（不缓存），改环境变量后重建组件即生效；
  - ``keys()`` 只返回出现过的键名，不含任何值，可安全用于接口暴露；
  - 值不合法时抛 ``ValueError``，错误信息带完整环境变量名，方便插件作者自查；
  - 宿主不解析也不校验这些键，配置错误的发现与提示由插件自己负责。
"""

from __future__ import annotations

import os
from collections.abc import Mapping

__all__ = ["PLUGIN_ENV_PREFIX", "PluginConfig", "plugin_config", "plugin_env_key"]

PLUGIN_ENV_PREFIX = "CAMWATCH_PLUGIN_"
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _normalize(text: str) -> str:
    return "".join(ch.upper() if ch.isalnum() else "_" for ch in text.strip())


def _slug(text: str, what: str) -> str:
    norm = _normalize(text)
    if not norm.strip("_"):
        raise ValueError(f"{what}不能为空")
    return norm


def plugin_env_key(plugin: str, key: str) -> str:
    """返回配置项对应的完整环境变量名（如 ``CAMWATCH_PLUGIN_ACME_OUT_PATH``）。"""
    return f"{PLUGIN_ENV_PREFIX}{_slug(plugin, '插件名')}_{_slug(key, '配置键')}"


class PluginConfig:
    """某个插件命名空间下的只读配置视图。

    ``env`` 默认取 ``os.environ``（实时读取）；测试可传入独立映射隔离进程环境。
    """

    def __init__(self, plugin: str, env: Mapping[str, str] | None = None) -> None:
        self.plugin = _slug(plugin, "插件名")
        self._prefix = f"{PLUGIN_ENV_PREFIX}{self.plugin}_"
        self._env = env

    def _source(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _lookup(self, key: str) -> str | None:
        return self._source().get(plugin_env_key(self.plugin, key))

    def keys(self) -> list[str]:
        """当前出现过的配置键（归一化、不含插件前缀，已排序），不包含任何值。"""
        return sorted(
            name[len(self._prefix):]
            for name in self._source()
            if name.startswith(self._prefix) and name != self._prefix
        )

    def get(self, key: str, default: str = "") -> str:
        raw = self._lookup(key)
        return default if raw is None else raw

    def get_int(self, key: str, default: int = 0) -> int:
        raw = self._lookup(key)
        if raw is None or not raw.strip():
            return default
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise ValueError(
                f"{plugin_env_key(self.plugin, key)} 需要整数，实际为 {raw!r}"
            ) from exc

    def get_float(self, key: str, default: float = 0.0) -> float:
        raw = self._lookup(key)
        if raw is None or not raw.strip():
            return default
        try:
            return float(raw.strip())
        except ValueError as exc:
            raise ValueError(
                f"{plugin_env_key(self.plugin, key)} 需要数值，实际为 {raw!r}"
            ) from exc

    def get_bool(self, key: str, default: bool = False) -> bool:
        raw = self._lookup(key)
        if raw is None or not raw.strip():
            return default
        low = raw.strip().lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError(
            f"{plugin_env_key(self.plugin, key)} 需要布尔值"
            f"（1/0、true/false、yes/no、on/off），实际为 {raw!r}"
        )


def plugin_config(plugin: str) -> PluginConfig:
    """返回插件的配置视图（命名为 ``plugin_config("acme")``）。"""
    return PluginConfig(plugin)
