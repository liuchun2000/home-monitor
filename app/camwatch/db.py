"""SQLite 持久层的顶层导入面。

实现位于 ``camwatch.storage``：分域 Repository 协议在 ``camwatch.storage.protocols``，
连接/schema 基座与各业务域 mixin 在 ``camwatch.storage.sqlite``，``Database`` 门面
由这些 mixin 组合而成。本模块只从上述模块导出 ``Database``、``SCHEMA_VERSION`` 等
常用符号，不定义实现。

统一从此处导出是为了让内部代码、脚本与测试拿到同一个 ``Database`` 类对象，
避免多处定义造成 ``isinstance`` 判定漂移；第三方插件只需依赖
``camwatch.storage.protocols`` 的协议形状。
"""

from __future__ import annotations

from .storage import DASHBOARD_MAX_CAMERAS, SCHEMA_VERSION, Database
from .storage.sqlite.base import _default_rules, _dump, _load

__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS", "_default_rules", "_dump", "_load",
]
