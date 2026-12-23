"""SQLite 持久层：空间 / 摄像头 / 事件规则 / 事件记录。

所有表都存 JSON 列的文本形式，读写用 Pydantic 模型做边界校验。
连接跨线程共享（pipeline worker 与 API 线程都会写），因此加锁并开启 WAL。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .auth import (
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    SessionRecord,
    UserRecord,
    hash_password,
)
from .models import (
    AnnotationEvent,
    Camera,
    EventRule,
    Incident,
    IncidentAnnotation,
    MissReport,
    Space,
    now_iso,
)
from .rule_specs import PRESET_RULES
from .timeutil import iso_to_epoch

# SQLite schema 版本（PRAGMA user_version）：用于增量列/索引迁移，避免手工 ALTER。
# v3：新增 users / sessions 表（登录鉴权）。
SCHEMA_VERSION = 3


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


class Database:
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
            self._migrate()

    def _migrate(self) -> None:
        """按 PRAGMA user_version 做幂等迁移：补派生列、回填历史行、重建数值时间索引。

        旧库所有事件塞在 data JSON 里，检索依赖 julianday(ts) 无法走索引；v2 把
        时间/空间/标注/复核状态等查询字段落到普通列 + 数值 epoch 索引，JSON 保留
        完整载荷供模型反序列化。全新库同样走这里（版本 0 → 2，无行可回填）。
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

    # ---------------------------------------------------------------- spaces
    def list_spaces(self) -> list[Space]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM spaces ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [Space(**dict(r)) for r in rows]

    def get_space(self, space_id: str) -> Space | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM spaces WHERE id=?", (space_id,)).fetchone()
        return Space(**dict(row)) if row else None

    def save_space(self, space: Space) -> Space:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO spaces(id,name,description,created_at,updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                     description=excluded.description, updated_at=excluded.updated_at""",
                (space.id, space.name, space.description, space.created_at, space.updated_at),
            )
        return space

    def delete_space(self, space_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM spaces WHERE id=?", (space_id,))
            return cur.rowcount > 0

    # ---------------------------------------------------------------- cameras
    def list_cameras(self) -> list[Camera]:
        with self._lock:
            # 配置创建顺序固定；updated_at 会随编辑甚至运行状态变化，不能用于列表排序。
            rows = self._conn.execute(
                "SELECT data FROM cameras "
                "ORDER BY json_extract(data, '$.created_at') ASC, id ASC"
            ).fetchall()
        return [Camera(**_load(r["data"], {})) for r in rows]

    def get_camera(self, camera_id: str) -> Camera | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM cameras WHERE id=?", (camera_id,)).fetchone()
        return Camera(**_load(row["data"], {})) if row else None

    def save_camera(self, camera: Camera) -> Camera:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO cameras(id,space_id,data,status,updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET space_id=excluded.space_id,
                     data=excluded.data, updated_at=excluded.updated_at""",
                (camera.id, camera.space_id, camera.model_dump_json(), camera.status, camera.updated_at),
            )
        return camera

    def delete_camera(self, camera_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM cameras WHERE id=?", (camera_id,))
            if cur.rowcount > 0:
                # 摄像头删除后看板不应留下幽灵条目（下一路会顶上位置）。
                self._conn.execute("DELETE FROM dashboard WHERE camera_id=?", (camera_id,))
                # 该摄像头的漏报报告一并清理，避免评估里出现已删摄像头的幽灵分组。
                self._conn.execute("DELETE FROM miss_reports WHERE camera_id=?", (camera_id,))
            return cur.rowcount > 0

    def delete_camera_incidents(self, camera_id: str) -> list[Incident]:
        """删除某摄像头全部事件及其标注时间线，返回原事件供调用方清理证据图/片段。"""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT id, data FROM incidents WHERE camera_id=?", (camera_id,)
            ).fetchall()
            if not rows:
                return []
            self._conn.execute(
                "DELETE FROM annotations WHERE incident_id IN "
                "(SELECT id FROM incidents WHERE camera_id=?)",
                (camera_id,),
            )
            self._conn.execute("DELETE FROM incidents WHERE camera_id=?", (camera_id,))
            return [Incident(**_load(r["data"], {})) for r in rows]

    def set_camera_status(self, camera_id: str, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
            # status 是运行时字段，不能污染配置的 updated_at，否则列表会随状态刷新重排。
            "UPDATE cameras SET status=? WHERE id=?",
            (status, camera_id),
            )

    # ---------------------------------------------------------------- dashboard
    def list_dashboard(self) -> list[str]:
        """综合监控看板的摄像头 id，按展示顺序（position 升序）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT camera_id FROM dashboard ORDER BY position ASC, added_at ASC, camera_id ASC"
            ).fetchall()
        return [r["camera_id"] for r in rows]

    def set_dashboard(self, camera_ids: list[str]) -> list[str]:
        """整体替换看板：去重保序、截断到上限，返回最终落库的 id 列表。"""
        seen: set[str] = set()
        ordered: list[str] = []
        for cid in camera_ids:
            if cid in seen:
                continue
            seen.add(cid)
            ordered.append(cid)
        ordered = ordered[:DASHBOARD_MAX_CAMERAS]
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM dashboard")
            ts = now_iso()
            for pos, cid in enumerate(ordered):
                self._conn.execute(
                    "INSERT INTO dashboard(camera_id, position, added_at) VALUES (?,?,?)",
                    (cid, pos, ts),
                )
        return ordered

    # ---------------------------------------------------------------- rules
    def list_rules(self) -> list[EventRule]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM rules "
                "ORDER BY json_extract(data, '$.created_at') ASC, id ASC"
            ).fetchall()
        return [EventRule(**_load(r["data"], {})) for r in rows]

    def get_rule(self, rule_id: str) -> EventRule | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM rules WHERE id=?", (rule_id,)).fetchone()
        return EventRule(**_load(row["data"], {})) if row else None

    def save_rule(self, rule: EventRule) -> EventRule:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO rules(id,data,updated_at) VALUES (?,?,?)
                   ON CONFLICT(id) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at""",
                (rule.id, rule.model_dump_json(), rule.updated_at),
            )
        return rule

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM rules WHERE id=?", (rule_id,))
            if cur.rowcount > 0:
                # 规则删除后漏报报告保留（时间区间仍有取证意义），但不再归属已删规则。
                self._conn.execute(
                    "UPDATE miss_reports SET rule_id='' WHERE rule_id=?", (rule_id,)
                )
            return cur.rowcount > 0

    # ---------------------------------------------------------------- incidents
    def add_incident(self, incident: Incident) -> Incident:
        epoch = iso_to_epoch(incident.ts)
        ann = incident.annotation
        annotation_label = str(ann.label) if ann is not None and ann.label else "unreviewed"
        evidence = incident.evidence or {}
        review_status = str(incident.review_status or evidence.get("review_status") or "")
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO incidents(
                       id,camera_id,rule_id,incident_type,severity,ts,ts_epoch,
                       space_id,annotation_label,review_status,is_candidate,data)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    incident.id,
                    incident.camera_id,
                    incident.rule_id,
                    incident.incident_type,
                    incident.severity,
                    incident.ts,
                    epoch if epoch is not None else 0.0,
                    incident.space_id or "",
                    annotation_label,
                    review_status,
                    1 if incident.is_candidate else 0,
                    incident.model_dump_json(),
                ),
            )
        return incident

    def get_incident(self, incident_id: str) -> Incident | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
        return Incident(**_load(row["data"], {})) if row else None

    def update_incident_note(self, incident_id: str, note: str) -> Incident | None:
        """兼容旧备注接口：更新 note；若已有标注则同步 annotation.reason（不追加时间线）。"""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            item.note = note
            if item.annotation is not None:
                item.annotation.reason = note
            self._conn.execute(
                "UPDATE incidents SET data=? WHERE id=?",
                (item.model_dump_json(), incident_id),
            )
            return item

    # ---------------------------------------------------------------- annotations (B)
    def update_incident_annotation(
        self, incident_id: str, label: str, reason: str = "", actor: str = ""
    ) -> Incident | None:
        """人工标注：更新状态+说明+处理人，追加一条时间线，并同步 note 兼容旧客户端。"""
        value = getattr(label, "value", label)
        ts = now_iso()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            ann = item.annotation or IncidentAnnotation()
            ann.label = str(value)
            ann.reason = reason
            ann.actor = actor
            ann.annotated_ts = ts
            ann.history = list(ann.history) + [
                AnnotationEvent(label=str(value), reason=reason, actor=actor, ts=ts)
            ]
            item.annotation = ann
            item.note = reason  # 兼容：旧字段与标注说明同步
            self._conn.execute(
                "UPDATE incidents SET data=?, annotation_label=? WHERE id=?",
                (item.model_dump_json(), str(value), incident_id),
            )
            self._conn.execute(
                "INSERT INTO annotations(incident_id,label,reason,actor,ts) VALUES (?,?,?,?,?)",
                (incident_id, str(value), reason, actor, ts),
            )
            return item

    def batch_annotate_incidents(
        self, ids: list[str], label: str, reason: str = "", actor: str = ""
    ) -> list[Incident]:
        """批量标注：逐个更新，忽略不存在的 id；返回实际更新的事件。"""
        out: list[Incident] = []
        for iid in dict.fromkeys(ids):
            item = self.update_incident_annotation(iid, label, reason, actor)
            if item is not None:
                out.append(item)
        return out

    def list_incident_annotations(self, incident_id: str) -> list[AnnotationEvent]:
        """返回某事件的标注时间线；旧数据只有 history 时回退读取它。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT label,reason,actor,ts FROM annotations "
                "WHERE incident_id=? ORDER BY id ASC",
                (incident_id,),
            ).fetchall()
        if rows:
            return [
                AnnotationEvent(
                    label=r["label"], reason=r["reason"] or "",
                    actor=r["actor"] or "", ts=r["ts"] or "",
                )
                for r in rows
            ]
        item = self.get_incident(incident_id)
        if item is not None and item.annotation is not None:
            return list(item.annotation.history)
        return []

    def update_incident_notify_decision(
        self, incident_id: str, decision: dict[str, Any]
    ) -> Incident | None:
        """A 组：把通知策略决策写回事件的 evidence.notify_decision。

        回调发生在 add_incident 之后，落库的是序列化副本；这里单独回写，
        让"通知是否被静默/去重吞掉"持久化，供评估与排障读取。失败不影响主流程。
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            evidence = dict(item.evidence or {})
            evidence["notify_decision"] = decision
            item.evidence = evidence
            self._conn.execute(
                "UPDATE incidents SET data=? WHERE id=?",
                (item.model_dump_json(), incident_id),
            )
            return item

    def update_incident_evidence(
        self, incident_id: str, frame_path: str, evidence_frame: dict[str, Any]
    ) -> Incident | None:
        """P5：后台证据保存完成后回填证据图路径与选帧依据。

        证据帧选帧（摔倒会逐帧重跑姿态）已移出主循环，落库时 frame_path 为空，
        由后台任务完成后补写。事件若已被用户删除，返回 None 让调用方清理孤儿图。
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            item.frame_path = frame_path
            evidence = dict(item.evidence or {})
            if evidence_frame:
                evidence["evidence_frame"] = evidence_frame
            item.evidence = evidence
            self._conn.execute(
                "UPDATE incidents SET data=? WHERE id=?",
                (item.model_dump_json(), incident_id),
            )
            return item

    def update_incident_clip(
        self, incident_id: str, clip_path: str, clip_meta: dict[str, Any] | None = None
    ) -> Incident | None:
        """D1/D2：事件触发录像编码完成后回填片段路径与元数据。

        clip_path 存相对 clips_dir 的路径（不泄露本机绝对路径）。事件若已被删除，
        返回 None 让调用方清理刚生成的孤儿片段。
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            item.clip_path = clip_path
            if clip_meta is not None:
                item.clip_meta = dict(clip_meta)
            self._conn.execute(
                "UPDATE incidents SET data=? WHERE id=?",
                (item.model_dump_json(), incident_id),
            )
            return item

    def clear_incident_clip(
        self, incident_id: str, *, cleaned_reason: str = ""
    ) -> Incident | None:
        """保留策略清理片段后清空 clip_path；clip_meta 保留并记录 cleaned 原因。"""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            if not item.clip_path:
                return item
            meta = dict(item.clip_meta or {})
            meta["cleaned"] = True
            if cleaned_reason:
                meta["cleaned_reason"] = cleaned_reason
            item.clip_meta = meta
            item.clip_path = ""
            self._conn.execute(
                "UPDATE incidents SET data=? WHERE id=?",
                (item.model_dump_json(), incident_id),
            )
            return item

    def update_incident_review(
        self, incident_id: str, review_status: str, *, verdict: dict[str, Any] | None = None
    ) -> Incident | None:
        """C2：把先发的候选事件更新为最终复核结果（confirmed / false_positive）。

        只改 evidence 里的复核字段，保留事件时间/标题/证据图/用户备注不变；
        复核是事后追加语义，不该重写事发时刻。
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            item = Incident(**_load(row["data"], {}))
            evidence = dict(item.evidence or {})
            evidence["review_status"] = review_status
            evidence["reviewed"] = True
            if verdict:
                evidence["review_verdict"] = verdict
            item.evidence = evidence
            # 一等字段与 evidence 副本同步；旧数据没有该字段时由默认值兜底。
            item.review_status = review_status
            self._conn.execute(
                "UPDATE incidents SET data=?, review_status=? WHERE id=?",
                (item.model_dump_json(), review_status, incident_id),
            )
            return item

    def delete_incident(self, incident_id: str) -> Incident | None:
        """删除事件并返回原记录，调用方可据此清理对应证据图。"""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT data FROM incidents WHERE id=?", (incident_id,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM incidents WHERE id=?", (incident_id,))
            self._conn.execute("DELETE FROM annotations WHERE incident_id=?", (incident_id,))
            return Incident(**_load(row["data"], {}))

    def delete_incidents(self, ids: list[str]) -> list[Incident]:
        """批量删除事件并返回被删记录，供调用方据此清理证据图。

        只删除确实存在的 id；不存在的直接忽略。用 SQL IN + 去重后的参数列表，
        在一次事务里完成，避免逐条删除的多次往返。
        """
        unique_ids = list(dict.fromkeys(ids))  # 去重且保序
        if not unique_ids:
            return []
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"SELECT data FROM incidents WHERE id IN ({placeholders})", unique_ids
            ).fetchall()
            if not rows:
                return []
            self._conn.execute(
                f"DELETE FROM incidents WHERE id IN ({placeholders})", unique_ids
            )
            self._conn.execute(
                f"DELETE FROM annotations WHERE incident_id IN ({placeholders})", unique_ids
            )
            return [Incident(**_load(r["data"], {})) for r in rows]

    def clear_incidents(self) -> list[Incident]:
        """清空全部事件并返回被删记录，供调用方据此清理证据图。"""
        with self._lock, self._conn:
            rows = self._conn.execute("SELECT data FROM incidents").fetchall()
            self._conn.execute("DELETE FROM incidents")
            self._conn.execute("DELETE FROM annotations")
            return [Incident(**_load(r["data"], {})) for r in rows]

    def list_incidents(self, camera_id: str | None = None, limit: int = 200) -> list[Incident]:
        sql = "SELECT data FROM incidents"
        args: list[Any] = []
        if camera_id:
            sql += " WHERE camera_id=?"
            args.append(camera_id)
        sql += " ORDER BY ts_epoch DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [Incident(**_load(r["data"], {})) for r in rows]

    @staticmethod
    def _incident_where(
        *,
        camera_id: str | None = None,
        space_id: str | None = None,
        incident_type: str | None = None,
        severity: str | None = None,
        annotation_label: str | None = None,
        review_status: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        """构建检索 WHERE 子句。时间比较统一用 julianday()，兼容历史 UTC/本地混存。"""
        where: list[str] = []
        args: list[Any] = []
        if camera_id:
            where.append("camera_id=?")
            args.append(camera_id)
        if space_id:
            where.append("space_id=?")
            args.append(space_id)
        if incident_type:
            where.append("incident_type=?")
            args.append(incident_type)
        if severity:
            where.append("severity=?")
            args.append(severity)
        if annotation_label:
            where.append("annotation_label=?")
            args.append(annotation_label)
        if review_status:
            where.append("review_status=?")
            args.append(review_status)
        if from_ts:
            epoch = iso_to_epoch(from_ts)
            if epoch is None:
                where.append("julianday(ts) >= julianday(?)")
                args.append(from_ts)
            else:
                where.append("ts_epoch >= ?")
                args.append(epoch)
        if to_ts:
            epoch = iso_to_epoch(to_ts)
            if epoch is None:
                where.append("julianday(ts) <= julianday(?)")
                args.append(to_ts)
            else:
                where.append("ts_epoch <= ?")
                args.append(epoch)
        return where, args

    def search_incidents(
        self,
        *,
        camera_id: str | None = None,
        space_id: str | None = None,
        incident_type: str | None = None,
        severity: str | None = None,
        annotation_label: str | None = None,
        review_status: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        page: int = 1,
        page_size: int = 50,
        sort: str = "ts_desc",
    ) -> tuple[list[Incident], int]:
        """D3 检索：返回 (当前页事件, 命中总数)。page/page_size 由调用方校验后再传。"""
        where, args = self._incident_where(
            camera_id=camera_id,
            space_id=space_id,
            incident_type=incident_type,
            severity=severity,
            annotation_label=annotation_label,
            review_status=review_status,
            from_ts=from_ts,
            to_ts=to_ts,
        )
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        order = "ts_epoch ASC, id ASC" if sort == "ts_asc" else "ts_epoch DESC, id DESC"
        offset = max(0, (int(page) - 1) * int(page_size))
        with self._lock:
            total_row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM incidents" + clause, args
            ).fetchone()
            rows = self._conn.execute(
                "SELECT data FROM incidents" + clause + f" ORDER BY {order} LIMIT ? OFFSET ?",
                [*args, int(page_size), offset],
            ).fetchall()
        total = int(total_row["n"]) if total_row else 0
        return [Incident(**_load(r["data"], {})) for r in rows], total

    def iter_incidents(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        chunk_size: int = 500,
    ) -> Iterator[Incident]:
        """按时间倒序分块流式遍历事件（keyset 分页，内存只保留一块）。

        供 /api/evaluation/summary 这类全量统计使用，替代 page_size=1_000_000 一次性
        物化所有 Incident；每块查询独立加锁，块间释放锁，不长时间阻塞管道写库。
        """
        where, args = self._incident_where(from_ts=from_ts, to_ts=to_ts)
        chunk = max(1, int(chunk_size))
        cursor_epoch: float | None = None
        cursor_id = ""
        while True:
            clauses = list(where)
            params = list(args)
            if cursor_epoch is not None:
                clauses.append("(ts_epoch < ? OR (ts_epoch = ? AND id < ?))")
                params.extend([cursor_epoch, cursor_epoch, cursor_id])
            clause = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            with self._lock:
                rows = self._conn.execute(
                    "SELECT ts_epoch, id, data FROM incidents" + clause
                    + " ORDER BY ts_epoch DESC, id DESC LIMIT ?",
                    [*params, chunk],
                ).fetchall()
            if not rows:
                break
            for row in rows:
                yield Incident(**_load(row["data"], {}))
            last = rows[-1]
            cursor_epoch = float(last["ts_epoch"]) if last["ts_epoch"] is not None else 0.0
            cursor_id = str(last["id"])
            if len(rows) < chunk:
                break

    def count_incidents(self, since_ts: str | None = None) -> int:
        with self._lock:
            if since_ts:
                epoch = iso_to_epoch(since_ts)
                if epoch is not None:
                    row = self._conn.execute(
                        "SELECT COUNT(*) AS n FROM incidents WHERE ts_epoch >= ?", (epoch,)
                    ).fetchone()
                else:
                    row = self._conn.execute(
                        "SELECT COUNT(*) AS n FROM incidents WHERE ts >= ?", (since_ts,)
                    ).fetchone()
            else:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM incidents").fetchone()
        return int(row["n"]) if row else 0

    # ---------------------------------------------------------------- miss reports (H)
    @staticmethod
    def _miss_report_from_row(row: sqlite3.Row) -> MissReport:
        return MissReport(
            id=row["id"],
            camera_id=row["camera_id"],
            rule_id=row["rule_id"] or "",
            start_ts=row["start_ts"],
            end_ts=row["end_ts"],
            kind=row["kind"],
            reason=row["reason"] or "",
            created_by=row["created_by"] or "",
            created_ts=row["created_ts"] or "",
        )

    def add_miss_report(self, report: MissReport) -> MissReport:
        start_epoch = iso_to_epoch(report.start_ts)
        end_epoch = iso_to_epoch(report.end_ts)
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO miss_reports(
                       id,camera_id,rule_id,start_ts,end_ts,start_epoch,end_epoch,
                       kind,reason,created_by,created_ts)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report.id,
                    report.camera_id,
                    report.rule_id,
                    report.start_ts,
                    report.end_ts,
                    start_epoch if start_epoch is not None else 0.0,
                    end_epoch if end_epoch is not None else 0.0,
                    report.kind,
                    report.reason,
                    report.created_by,
                    report.created_ts,
                ),
            )
        return report

    def list_miss_reports(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        camera_id: str | None = None,
    ) -> list[MissReport]:
        """列出与 [from_ts, to_ts] 有重叠的漏报/负样本区间（无时间条件则全部）。"""
        where: list[str] = []
        args: list[Any] = []
        if camera_id:
            where.append("camera_id=?")
            args.append(camera_id)
        if from_ts:
            epoch = iso_to_epoch(from_ts)
            if epoch is None:
                where.append("julianday(end_ts) >= julianday(?)")
                args.append(from_ts)
            else:
                where.append("end_epoch >= ?")
                args.append(epoch)
        if to_ts:
            epoch = iso_to_epoch(to_ts)
            if epoch is None:
                where.append("julianday(start_ts) <= julianday(?)")
                args.append(to_ts)
            else:
                where.append("start_epoch <= ?")
                args.append(epoch)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM miss_reports" + clause
                + " ORDER BY start_epoch DESC, id DESC",
                args,
            ).fetchall()
        return [self._miss_report_from_row(r) for r in rows]

    def get_miss_report(self, report_id: str) -> MissReport | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM miss_reports WHERE id=?", (report_id,)
            ).fetchone()
        return self._miss_report_from_row(row) if row else None

    def delete_miss_report(self, report_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM miss_reports WHERE id=?", (report_id,))
            return cur.rowcount > 0

    # ---------------------------------------------------------------- users / sessions
    @staticmethod
    def _user_from_row(row: sqlite3.Row) -> UserRecord:
        return UserRecord(
            id=int(row["id"]),
            username=str(row["username"]),
            password_hash=str(row["password_hash"]),
            must_change_password=bool(row["must_change_password"]),
            failed_attempts=int(row["failed_attempts"] or 0),
            locked_until=float(row["locked_until"] or 0.0),
            last_login_at=str(row["last_login_at"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"]) if row else 0

    def get_user_by_username(self, username: str) -> UserRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username=?", (username,)
            ).fetchone()
        return self._user_from_row(row) if row else None

    def get_user(self, user_id: int) -> UserRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        return self._user_from_row(row) if row else None

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        must_change_password: bool = True,
    ) -> int:
        """新增用户；用户名重复时抛 sqlite3.IntegrityError。"""
        now = now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """INSERT INTO users(
                       username, password_hash, must_change_password, created_at, updated_at)
                   VALUES (?,?,?,?,?)""",
                (username, password_hash, 1 if must_change_password else 0, now, now),
            )
            return int(cur.lastrowid or 0)

    def update_user_login_failure(
        self, user_id: int, failed_attempts: int, locked_until: float
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET failed_attempts=?, locked_until=?, updated_at=? WHERE id=?",
                (int(failed_attempts), float(locked_until), now_iso(), int(user_id)),
            )

    def mark_user_login_success(self, user_id: int) -> None:
        now = now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET failed_attempts=0, locked_until=0,
                       last_login_at=?, updated_at=? WHERE id=?""",
                (now, now, int(user_id)),
            )

    def update_user_password(self, user_id: int, password_hash: str) -> None:
        """改密：写入新哈希、清除首登改密标记与失败计数。"""
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET password_hash=?, must_change_password=0,
                       failed_attempts=0, locked_until=0, updated_at=? WHERE id=?""",
                (password_hash, now_iso(), int(user_id)),
            )

    def reset_user_password(self, user_id: int, password_hash: str) -> None:
        """管理脚本重置密码：写入哈希，并恢复首登强制改密、解锁登录失败锁定。"""
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET password_hash=?, must_change_password=1,
                       failed_attempts=0, locked_until=0, updated_at=? WHERE id=?""",
                (password_hash, now_iso(), int(user_id)),
            )

    def create_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        csrf_token: str,
        expires_at: float | None,
        created_at: float,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO sessions(
                       token_hash, user_id, csrf_token, expires_at, created_at)
                   VALUES (?,?,?,?,?)""",
                (token_hash, int(user_id), csrf_token, expires_at, float(created_at)),
            )

    def get_session_with_user(
        self, token_hash: str
    ) -> tuple[SessionRecord, UserRecord] | None:
        """按令牌摘要取会话及其用户（过期判断交给调用方，便于记录过期原因）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE token_hash=?", (token_hash,)
            ).fetchone()
            if row is None:
                return None
            user_row = self._conn.execute(
                "SELECT * FROM users WHERE id=?", (int(row["user_id"]),)
            ).fetchone()
        if user_row is None:
            return None
        session = SessionRecord(
            token_hash=str(row["token_hash"]),
            user_id=int(row["user_id"]),
            csrf_token=str(row["csrf_token"]),
            expires_at=(
                float(row["expires_at"]) if row["expires_at"] is not None else None
            ),
            created_at=float(row["created_at"]),
        )
        return session, self._user_from_row(user_row)

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def delete_user_sessions(self, user_id: int) -> None:
        """吊销某用户全部会话（改密/禁用后调用）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE user_id=?", (int(user_id),))

    def delete_expired_sessions(self, now: float) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (float(now),),
            )
            return int(cur.rowcount or 0)

    # ---------------------------------------------------------------- cooldowns
    # 冷却截止存墙上时间（time.time() + cooldown_s），与单调时钟无关，
    # 因此既能跨 worker 重建也能跨进程重启恢复。是否启用由全局开关 cooldown_persist 决定。
    def get_cooldown(self, camera_id: str, rule_id: str) -> float:
        """返回该 (摄像头,规则) 的冷却截止墙上时间戳；无记录或过期返回 0.0。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT until_wall FROM cooldowns WHERE camera_id=? AND rule_id=?",
                (camera_id, rule_id),
            ).fetchone()
        until = float(row["until_wall"]) if row else 0.0
        return until if until > time.time() else 0.0

    def get_cooldown_rule_ids(self, camera_id: str) -> list[str]:
        """返回该摄像头全部冷却记录对应的规则 ID（包括已过期记录）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT rule_id FROM cooldowns WHERE camera_id=? ORDER BY rule_id",
                (camera_id,),
            ).fetchall()
        return [str(row["rule_id"]) for row in rows]

    def get_cooldowns(self, camera_id: str) -> dict[str, float]:
        """返回该摄像头所有未过期规则的冷却截止 {rule_id: until_wall}。"""
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT rule_id, until_wall FROM cooldowns WHERE camera_id=?", (camera_id,)
            ).fetchall()
        return {
            r["rule_id"]: float(r["until_wall"])
            for r in rows
            if float(r["until_wall"]) > now
        }

    def set_cooldown(self, camera_id: str, rule_id: str, until_wall: float) -> None:
        """写入/更新冷却截止墙上时间戳（upsert）。"""
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO cooldowns(camera_id,rule_id,until_wall) VALUES(?,?,?)
                   ON CONFLICT(camera_id,rule_id) DO UPDATE SET until_wall=excluded.until_wall""",
                (camera_id, rule_id, float(until_wall)),
            )

    def delete_cooldown(self, camera_id: str, rule_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM cooldowns WHERE camera_id=? AND rule_id=?", (camera_id, rule_id)
            )

    def delete_camera_cooldowns(self, camera_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM cooldowns WHERE camera_id=?", (camera_id,))


# --------------------------------------------------------------------------- 预置规则
def _default_rules() -> list[EventRule]:
    """5 类预置事件规则——唯一事实来源在 rule_specs.PRESET_RULES。

    参数取"家用还够用"的折中值：摔倒要看清过程所以窗口长、抽样密；
    窗户/漏水是低频状态判断，巡检可以很慢；冷却时间用来压住重复告警。
    这些都可在界面里改；要改初始化默认值请改 rule_specs.py，不要在这里改。
    """
    return [EventRule(**spec) for spec in PRESET_RULES]

__all__ = ["Database"]
