"""存储层：协议、SQLite 实现与后端装配入口。

  - ``camwatch.storage.protocols``：分域 Repository 协议，定义宿主内部依赖的接口形状；
  - ``camwatch.storage.sqlite``：SQLite 实现，由各业务域 mixin 组合成 ``Database`` 门面；
  - ``camwatch.storage.factory``：``build_storage(settings)`` 负责后端选择，
    ``validate_storage(db)`` 做协议校验（D1 注入点）。

协议与实现分离使 worker/服务层只依赖 Repository 接口，可由 factory 注入其它后端；
``camwatch.db`` 导出本模块的 ``Database`` 等符号供内部与脚本使用。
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
