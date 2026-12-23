"""SQLite 持久层兼容入口（re-export）。

实现已按业务域拆分到 ``camwatch.storage``：分域协议在 ``camwatch.storage.protocols``，
SQLite mixin 实现与 ``Database`` 门面在 ``camwatch.storage.sqlite``。本模块保留旧
导入路径 ``from camwatch.db import Database`` 供既有代码/测试/脚本使用。
"""

from __future__ import annotations

from .storage import DASHBOARD_MAX_CAMERAS, SCHEMA_VERSION, Database
from .storage.sqlite.base import _default_rules, _dump, _load

__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS", "_default_rules", "_dump", "_load",
]
