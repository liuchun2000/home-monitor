"""SQLite 存储基座：连接/锁、schema 初始化与迁移、预置数据种子。

其余业务域 mixin（spaces/cameras/...）通过继承 ``SqliteStore`` 共享 ``_conn`` / ``_lock``
类型声明；``Database`` 门面在 ``sqlite/__init__.py`` 中组合全部 mixin。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ...auth import DEFAULT_PASSWORD, DEFAULT_USERNAME, hash_password
from ...models import EventRule, now_iso
from ...rule_specs import PRESET_RULES
from ...timeutil import iso_to_epoch

# SQLite schema 版本（PRAGMA user_version）：用于增量列/索引迁移，避免手工 ALTER。
# v3：新增 users / sessions 表（登录鉴权）。
# v4：新增 pets / pet_states / pet_events 表（M4 宠物丢失跨摄像头状态机，可选仓储能力）。
# v5：新增 watch_zones / zone_bindings / zone_states 表（M5 空间级区域 ROI 与规则状态持久化）。
# v6：新增 sensor_events / sensor_states 表（M6 外部传感器输入与融合，可选仓储能力）。
SCHEMA_VERSION = 6


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


# 综合监控看板最多同时播放的摄像头路数（九宫格）。
DASHBOARD_MAX_CAMERAS = 9

# M4（schema v4）：宠物状态机新增表（独立常量，避免 _init_schema 超函数长度守卫）。
_PETS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pets (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    species TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pets_space
    ON pets(space_id);
CREATE TABLE IF NOT EXISTS pet_states (
    pet_id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    state TEXT NOT NULL,
    last_seen_epoch REAL,
    data TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pet_states_space
    ON pet_states(space_id);
CREATE TABLE IF NOT EXISTS pet_events (
    id TEXT PRIMARY KEY,
    pet_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    ts TEXT,
    ts_epoch REAL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pet_events_pet
    ON pet_events(pet_id, ts_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_pet_events_space
    ON pet_events(space_id, ts_epoch DESC);
"""


# M5（schema v5）：空间级区域 ROI 与规则状态持久化新增表。
_ZONES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watch_zones (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'region',
    enabled INTEGER NOT NULL DEFAULT 1,
    data TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_watch_zones_space
    ON watch_zones(space_id);
CREATE TABLE IF NOT EXISTS zone_bindings (
    id TEXT PRIMARY KEY,
    zone_id TEXT NOT NULL,
    camera_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    data TEXT NOT NULL,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_zone_bindings_camera_rule
    ON zone_bindings(camera_id, rule_id);
CREATE INDEX IF NOT EXISTS idx_zone_bindings_zone
    ON zone_bindings(zone_id);
CREATE TABLE IF NOT EXISTS zone_states (
    camera_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    zone_id TEXT NOT NULL DEFAULT '',
    last_verdict INTEGER,
    data TEXT NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (camera_id, rule_id)
);
CREATE INDEX IF NOT EXISTS idx_zone_states_camera
    ON zone_states(camera_id);
"""


# M6（schema v6）：传感器历史事件与最新状态新增表。
_SENSORS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sensor_events (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    zone_id TEXT NOT NULL DEFAULT '',
    sensor_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    ts TEXT,
    ts_epoch REAL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sensor_events_space
    ON sensor_events(space_id, ts_epoch DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_sensor_events_sensor
    ON sensor_events(space_id, sensor_id, ts_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_sensor_events_zone
    ON sensor_events(zone_id);
CREATE TABLE IF NOT EXISTS sensor_states (
    space_id TEXT NOT NULL,
    sensor_id TEXT NOT NULL,
    zone_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'http',
    last_ts TEXT,
    data TEXT NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (space_id, sensor_id)
);
CREATE INDEX IF NOT EXISTS idx_sensor_states_zone
    ON sensor_states(zone_id);
CREATE INDEX IF NOT EXISTS idx_sensor_states_space
    ON sensor_states(space_id);
"""


class SqliteStore:
    """SQLite mixin 共享基座：只声明连接与锁属性，供 mypy 检查 mixin 方法。"""

    db_path: str
    _lock: Any
    _conn: sqlite3.Connection


class DatabaseBase(SqliteStore):
    def __init__(self, db_path: str):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._init_schema()
        self.seed_default_rules()
        self.seed_default_user()

    @property
    def schema_version(self) -> int:
        """当前库的 SQLite schema 版本（PRAGMA user_version，迁移后应等于 SCHEMA_VERSION）。"""
        row = self._conn.execute("PRAGMA user_version").fetchone()
        return int(row[0] or 0)

    # ---------------------------------------------------------------- schema
    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS spaces (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS rules (
                    id TEXT PRIMARY KEY,
                    data TEXT NOT NULL,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS cameras (
                    id TEXT PRIMARY KEY,
                    space_id TEXT NOT NULL,
                    data TEXT NOT NULL,
                    status TEXT DEFAULT 'stopped',
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    camera_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    incident_type TEXT NOT NULL,
                    severity TEXT,
                    ts TEXT,
                    ts_epoch REAL,
                    space_id TEXT DEFAULT '',
                    annotation_label TEXT DEFAULT 'unreviewed',
                    review_status TEXT DEFAULT '',
                    is_candidate INTEGER DEFAULT 0,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cooldowns (
                    camera_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    until_wall REAL NOT NULL,
                    PRIMARY KEY (camera_id, rule_id)
                );
                CREATE TABLE IF NOT EXISTS dashboard (
                    camera_id TEXT PRIMARY KEY,
                    position INTEGER NOT NULL,
                    added_at TEXT
                );
                CREATE TABLE IF NOT EXISTS annotations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    incident_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    actor TEXT DEFAULT '',
                    ts TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_annotations_incident
                    ON annotations(incident_id, id);
                CREATE TABLE IF NOT EXISTS miss_reports (
                    id TEXT PRIMARY KEY,
                    camera_id TEXT NOT NULL,
                    rule_id TEXT DEFAULT '',
                    start_ts TEXT NOT NULL,
                    end_ts TEXT NOT NULL,
                    start_epoch REAL,
                    end_epoch REAL,
                    kind TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    created_by TEXT DEFAULT '',
                    created_ts TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_miss_reports_camera
                    ON miss_reports(camera_id);
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    must_change_password INTEGER DEFAULT 0,
                    failed_attempts INTEGER DEFAULT 0,
                    locked_until REAL DEFAULT 0,
                    last_login_at TEXT DEFAULT '',
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    csrf_token TEXT NOT NULL,
                    expires_at REAL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sessions_user
                    ON sessions(user_id);
                """
            )
            self._conn.executescript(_PETS_SCHEMA_SQL)
            self._conn.executescript(_ZONES_SCHEMA_SQL)
            self._conn.executescript(_SENSORS_SCHEMA_SQL)
            self._migrate()

    def _migrate(self) -> None:
        """按 PRAGMA user_version 做幂等迁移：补派生列、回填历史行、重建数值时间索引。

        旧库所有事件塞在 data JSON 里，检索依赖 julianday(ts) 无法走索引；v2 把
        时间/空间/标注/复核状态等查询字段落到普通列 + 数值 epoch 索引，JSON 保留
        完整载荷供模型反序列化。全新库同样走这里（版本 0 → 6，无行可回填）。
        v3 users/sessions、v4 pets/pet_states/pet_events、v5 watch_zones/zone_bindings/
        zone_states 与 v6 sensor_events/sensor_states 均为新增表：由 _init_schema 的
        CREATE TABLE IF NOT EXISTS 幂等建好，迁移只需刷新 user_version（版本 0 → 6）。
        """
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if version >= SCHEMA_VERSION:
            return
        additions = (
            ("incidents", "ts_epoch", "REAL"),
            ("incidents", "space_id", "TEXT DEFAULT ''"),
            ("incidents", "annotation_label", "TEXT DEFAULT 'unreviewed'"),
            ("incidents", "review_status", "TEXT DEFAULT ''"),
            ("incidents", "is_candidate", "INTEGER DEFAULT 0"),
            ("miss_reports", "start_epoch", "REAL"),
            ("miss_reports", "end_epoch", "REAL"),
        )
        for table, column, ddl in additions:
            cols = {
                str(r["name"])
                for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        self._backfill_incident_columns()
        self._backfill_miss_report_epochs()
        # 旧的文本 ts 索引在偏移混存时排序/范围都不对，且 julianday(ts) 无法使用；删掉重建。
        self._conn.execute("DROP INDEX IF EXISTS idx_incidents_ts")
        self._conn.execute("DROP INDEX IF EXISTS idx_incidents_camera")
        self._conn.execute("DROP INDEX IF EXISTS idx_miss_reports_time")
        self._conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_incidents_ts_epoch
                ON incidents(ts_epoch DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_incidents_camera_epoch
                ON incidents(camera_id, ts_epoch DESC);
            CREATE INDEX IF NOT EXISTS idx_incidents_space_epoch
                ON incidents(space_id, ts_epoch DESC);
            CREATE INDEX IF NOT EXISTS idx_incidents_annotation_epoch
                ON incidents(annotation_label, ts_epoch DESC);
            CREATE INDEX IF NOT EXISTS idx_incidents_review_epoch
                ON incidents(review_status, ts_epoch DESC);
            CREATE INDEX IF NOT EXISTS idx_miss_reports_epoch
                ON miss_reports(start_epoch, end_epoch);
            """
        )
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _backfill_incident_columns(self) -> None:
        rows = self._conn.execute("SELECT id, ts, data FROM incidents").fetchall()
        updates: list[tuple[Any, ...]] = []
        for row in rows:
            data = _load(row["data"], {})
            if not isinstance(data, dict):
                data = {}
            epoch = iso_to_epoch(data.get("ts"))
            if epoch is None:
                epoch = iso_to_epoch(row["ts"])
            space_id = str(data.get("space_id") or "")
            ann = data.get("annotation")
            label = "unreviewed"
            if isinstance(ann, dict) and ann.get("label"):
                label = str(ann["label"])
            ev = data.get("evidence")
            ev = ev if isinstance(ev, dict) else {}
            review_status = str(data.get("review_status") or ev.get("review_status") or "")
            is_candidate = 1 if data.get("is_candidate") else 0
            updates.append((
                epoch if epoch is not None else 0.0,
                space_id,
                label,
                review_status,
                is_candidate,
                row["id"],
            ))
        if updates:
            self._conn.executemany(
                "UPDATE incidents SET ts_epoch=?, space_id=?, annotation_label=?, "
                "review_status=?, is_candidate=? WHERE id=?",
                updates,
            )

    def _backfill_miss_report_epochs(self) -> None:
        rows = self._conn.execute(
            "SELECT id, start_ts, end_ts FROM miss_reports"
        ).fetchall()
        updates: list[tuple[Any, ...]] = []
        for row in rows:
            start = iso_to_epoch(row["start_ts"])
            end = iso_to_epoch(row["end_ts"])
            updates.append((
                start if start is not None else 0.0,
                end if end is not None else 0.0,
                row["id"],
            ))
        if updates:
            self._conn.executemany(
                "UPDATE miss_reports SET start_epoch=?, end_epoch=? WHERE id=?", updates
            )

    def seed_default_rules(self) -> None:
        """首次启动写入 5 类预置事件规则，用户可在界面调整参数。"""
        defaults = _default_rules()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM rules").fetchone()
            if row["n"] > 0:
                return
            for rule in defaults:
                self._conn.execute(
                    "INSERT OR IGNORE INTO rules(id, data, updated_at) VALUES (?,?,?)",
                    (rule.id, rule.model_dump_json(), rule.updated_at),
                )

    def seed_default_user(self) -> None:
        """首次启动创建默认管理员 admin/admin，并标记首次登录必须改密。

        只在 users 表为空时种入；已有用户（含已改密）时不做任何改动。
        多个进程同时初始化时由 username UNIQUE + INSERT OR IGNORE 兜底。
        """
        with self._lock, self._conn:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            if row and int(row["n"]) > 0:
                return
            now = now_iso()
            self._conn.execute(
                """INSERT OR IGNORE INTO users(
                       username, password_hash, must_change_password, created_at, updated_at)
                   VALUES (?,?,?,?,?)""",
                (DEFAULT_USERNAME, hash_password(DEFAULT_PASSWORD), 1, now, now),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# --------------------------------------------------------------------------- 预置规则
def _default_rules() -> list[EventRule]:
    """5 类预置事件规则——唯一事实来源在 rule_specs.PRESET_RULES。

    参数取"家用还够用"的折中值：摔倒要看清过程所以窗口长、抽样密；
    窗户/漏水是低频状态判断，巡检可以很慢；冷却时间用来压住重复告警。
    这些都可在界面里改；要改初始化默认值请改 rule_specs.py，不要在这里改。
    """
    return [EventRule(**spec) for spec in PRESET_RULES]
