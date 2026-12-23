"""存储层：按业务域拆分的协议、SQLite 实现与后端装配入口。

  - ``camwatch.storage.protocols``：分域 Repository 协议（宿主内部依赖的接口形状）；
  - ``camwatch.storage.sqlite``：SQLite 实现（各业务域 mixin 组合成的 ``Database`` 门面）；
  - ``camwatch.storage.factory``：``build_storage(settings)`` 后端选择与
    ``validate_storage(db)`` 协议校验（D1 注入点）。

旧导入路径 ``from camwatch.db import Database`` 仍可用（``camwatch/db.py`` 仅做 re-export）。
"""

from __future__ import annotations

from .factory import (
    StorageConfigError,
    available_backends,
    build_storage,
    validate_storage,
)
from .protocols import (
    CameraRepository,
    CooldownRepository,
    DashboardRepository,
    EvaluationRepository,
    IncidentRepository,
    PetRepository,
    RuleRepository,
    SensorRepository,
    SessionRepository,
    SpaceRepository,
    Storage,
    UserRepository,
    ZoneRepository,
)
from .sqlite import DASHBOARD_MAX_CAMERAS, SCHEMA_VERSION, Database

__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS",
    "SpaceRepository", "CameraRepository", "DashboardRepository", "RuleRepository",
    "IncidentRepository", "EvaluationRepository", "UserRepository", "SessionRepository",
    "CooldownRepository", "PetRepository", "ZoneRepository", "SensorRepository",
    "Storage",
    "StorageConfigError", "available_backends", "build_storage", "validate_storage",
]
