"""SQLite 存储实现：按业务域 mixin 组合出的 ``Database`` 门面。

``DatabaseBase`` 提供单一连接、写锁、schema 版本与迁移等基础能力；各业务域
SQL 按表分组在独立 mixin 中，由 ``Database`` 多重继承组合成完整的持久层接口，
使每个域的实现可独立维护而共用同一连接与事务边界。
"""

from __future__ import annotations

from .base import DASHBOARD_MAX_CAMERAS, SCHEMA_VERSION, DatabaseBase, _default_rules, _dump, _load
from .cameras import CamerasMixin
from .cooldowns import CooldownsMixin
from .dashboard import DashboardMixin
from .incidents import IncidentsMixin
from .miss_reports import MissReportsMixin
from .pets import PetsMixin
from .rules import RulesMixin
from .sensors import SensorsMixin
from .spaces import SpacesMixin
from .users import SessionsMixin, UsersMixin
from .zones import ZonesMixin


class Database(
    DatabaseBase,
    SpacesMixin,
    CamerasMixin,
    DashboardMixin,
    RulesMixin,
    IncidentsMixin,
    MissReportsMixin,
    UsersMixin,
    SessionsMixin,
    CooldownsMixin,
    PetsMixin,
    ZonesMixin,
    SensorsMixin,
):
    """SQLite 持久层门面：组合各业务域 mixin 提供完整存储接口。"""


__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS", "_default_rules", "_dump", "_load",
]
