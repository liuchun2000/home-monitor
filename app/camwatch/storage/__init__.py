"""存储层：按业务域拆分的协议与 SQLite 实现。

  - ``camwatch.storage.protocols``：分域 Repository 协议（宿主内部依赖的接口形状）；
  - ``camwatch.storage.sqlite``：SQLite 实现（各业务域 mixin 组合成的 ``Database`` 门面）。

旧导入路径 ``from camwatch.db import Database`` 仍可用（``camwatch/db.py`` 仅做 re-export）。
"""

from __future__ import annotations

from .protocols import (
    CameraRepository,
    CooldownRepository,
    DashboardRepository,
    EvaluationRepository,
    IncidentRepository,
    RuleRepository,
    SessionRepository,
    SpaceRepository,
    Storage,
    UserRepository,
)
from .sqlite import DASHBOARD_MAX_CAMERAS, SCHEMA_VERSION, Database

__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS",
    "SpaceRepository", "CameraRepository", "DashboardRepository", "RuleRepository",
    "IncidentRepository", "EvaluationRepository", "UserRepository", "SessionRepository",
    "CooldownRepository", "Storage",
]
