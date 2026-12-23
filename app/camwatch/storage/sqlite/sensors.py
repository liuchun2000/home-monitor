"""SQLite 传感器仓储（M6，可选仓储能力 SensorRepository）：历史事件与最新状态。

表结构（schema v6）：
  - ``sensor_events``：每条读数事件（id + 空间/区域/传感器/类型/状态/active 索引列）；
  - ``sensor_states``：每个（空间, sensor_id）一条最新状态（主键 space_id, sensor_id）。
"""

from __future__ import annotations

from typing import Any

from ...models import SensorEvent, SensorState
from ...timeutil import iso_to_epoch
from .base import SqliteStore, _dump, _load

_SENSOR_EVENT_LIMIT_MAX = 1000


def _event_from_row(row: Any) -> SensorEvent:
    return SensorEvent.model_validate(_load(row["data"], {}))


def _state_from_row(row: Any) -> SensorState:
    return SensorState.model_validate(_load(row["data"], {}))


class SensorsMixin(SqliteStore):
    """传感器事件与最新状态的 SQLite 实现（SensorRepository 可选能力）。"""

    def add_sensor_event(self, event: SensorEvent) -> SensorEvent:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO sensor_events(
                       id, space_id, zone_id, sensor_id, kind, state, active,
                       ts, ts_epoch, data)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    event.id, event.space_id, event.zone_id, event.sensor_id,
                    event.kind, event.state, 1 if event.active else 0,
                    event.ts, iso_to_epoch(event.ts),
                    _dump(event.model_dump(mode="json")),
                ),
            )
        return event

    def list_sensor_events(
        self,
        *,
        space_id: str | None = None,
        zone_id: str | None = None,
        sensor_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[SensorEvent]:
        limit_n = max(1, min(int(limit), _SENSOR_EVENT_LIMIT_MAX))
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("space_id", space_id), ("zone_id", zone_id),
            ("sensor_id", sensor_id), ("kind", kind),
        ):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit_n)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT data FROM sensor_events {where} "
                "ORDER BY ts_epoch DESC, rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def list_sensor_states(
        self,
        *,
        space_id: str | None = None,
        zone_id: str | None = None,
        kind: str | None = None,
    ) -> list[SensorState]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("space_id", space_id), ("zone_id", zone_id), ("kind", kind),
        ):
            if value:
                clauses.append(f"{column}=?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT data FROM sensor_states {where} "
                "ORDER BY updated_at DESC, space_id, sensor_id",
                tuple(params),
            ).fetchall()
        return [_state_from_row(row) for row in rows]

    def get_sensor_state(self, space_id: str, sensor_id: str) -> SensorState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM sensor_states WHERE space_id=? AND sensor_id=?",
                (space_id, sensor_id),
            ).fetchone()
        return _state_from_row(row) if row is not None else None

    def save_sensor_state(self, state: SensorState) -> SensorState:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO sensor_states(
                       space_id, sensor_id, zone_id, kind, state, active,
                       source, last_ts, data, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(space_id, sensor_id) DO UPDATE SET
                       zone_id=excluded.zone_id, kind=excluded.kind,
                       state=excluded.state, active=excluded.active,
                       source=excluded.source, last_ts=excluded.last_ts,
                       data=excluded.data, updated_at=excluded.updated_at""",
                (
                    state.space_id, state.sensor_id, state.zone_id, state.kind,
                    state.state, 1 if state.active else 0, state.source,
                    state.last_ts, _dump(state.model_dump(mode="json")), state.updated_at,
                ),
            )
        return state

    def delete_sensor_state(self, space_id: str, sensor_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM sensor_states WHERE space_id=? AND sensor_id=?",
                (space_id, sensor_id),
            )
            return cur.rowcount > 0

    def delete_sensors_for_space(self, space_id: str) -> int:
        """空间删除级联：清掉该空间全部传感器状态与历史事件，返回删除的状态行数。"""
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM sensor_events WHERE space_id=?", (space_id,)
            )
            cur = self._conn.execute(
                "DELETE FROM sensor_states WHERE space_id=?", (space_id,)
            )
            return int(cur.rowcount or 0)
