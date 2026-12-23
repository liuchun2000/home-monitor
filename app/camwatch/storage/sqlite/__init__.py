"""SQLite 存储实现：按业务域 mixin 组合出的 ``Database`` 门面。"""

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
    """SQLite 持久层门面：接口与拆分前单文件 ``Database`` 完全一致。"""


__all__ = [
    "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS", "_default_rules", "_dump", "_load",
]
