"""SQLite 区域仓储（M5，可选仓储能力 ZoneRepository）：空间级区域、绑定与规则状态。

表结构（schema v5）：
  - ``watch_zones``：区域 JSON + 空间/类型/启用索引列；
  - ``zone_bindings``：摄像头+规则 → 区域绑定（唯一索引 camera_id, rule_id）；
  - ``zone_states``：schedule 规则最近判定（主键 camera_id, rule_id），跨重建/重启保留。
"""

from __future__ import annotations

from typing import Any

from ...models import WatchZone, ZoneBinding, ZoneState
from .base import SqliteStore, _dump, _load


def _zone_from_row(row: Any) -> WatchZone:
    return WatchZone.model_validate(_load(row["data"], {}))


def _binding_from_row(row: Any) -> ZoneBinding:
    return ZoneBinding.model_validate(_load(row["data"], {}))


def _state_from_row(row: Any) -> ZoneState:
    return ZoneState.model_validate(_load(row["data"], {}))


class ZonesMixin(SqliteStore):
    """空间级区域、区域绑定与规则状态的 SQLite 实现（ZoneRepository 可选能力）。"""

    # ------------------------------------------------------------- 区域
    def list_zones(self, space_id: str | None = None) -> list[WatchZone]:
        with self._lock:
            if space_id:
                rows = self._conn.execute(
                    "SELECT data FROM watch_zones WHERE space_id=? ORDER BY updated_at DESC, id",
                    (space_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT data FROM watch_zones ORDER BY updated_at DESC, id"
                ).fetchall()
        return [_zone_from_row(row) for row in rows]

    def get_zone(self, zone_id: str) -> WatchZone | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM watch_zones WHERE id=?", (zone_id,)
            ).fetchone()
        return _zone_from_row(row) if row is not None else None

    def save_zone(self, zone: WatchZone) -> WatchZone:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO watch_zones(id, space_id, kind, enabled, data, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       space_id=excluded.space_id, kind=excluded.kind,
                       enabled=excluded.enabled, data=excluded.data,
                       updated_at=excluded.updated_at""",
                (
                    zone.id, zone.space_id, zone.kind, 1 if zone.enabled else 0,
                    _dump(zone.model_dump(mode="json")), zone.updated_at,
                ),
            )
        return zone

    def delete_zone(self, zone_id: str) -> bool:
        """删除区域并级联清掉其绑定与绑定引用的规则状态。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM zone_states WHERE zone_id=?", (zone_id,))
            self._conn.execute("DELETE FROM zone_bindings WHERE zone_id=?", (zone_id,))
            cur = self._conn.execute("DELETE FROM watch_zones WHERE id=?", (zone_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------- 绑定
    def list_zone_bindings(
        self,
        *,
        zone_id: str | None = None,
        camera_id: str | None = None,
        rule_id: str | None = None,
    ) -> list[ZoneBinding]:
        clauses: list[str] = []
        params: list[Any] = []
        if zone_id:
            clauses.append("zone_id=?")
            params.append(zone_id)
        if camera_id:
            clauses.append("camera_id=?")
            params.append(camera_id)
        if rule_id:
            clauses.append("rule_id=?")
            params.append(rule_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT data FROM zone_bindings {where} ORDER BY updated_at DESC, id",
                tuple(params),
            ).fetchall()
        return [_binding_from_row(row) for row in rows]

    def get_zone_binding(self, binding_id: str) -> ZoneBinding | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM zone_bindings WHERE id=?", (binding_id,)
            ).fetchone()
        return _binding_from_row(row) if row is not None else None

    def save_zone_binding(self, binding: ZoneBinding) -> ZoneBinding:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO zone_bindings(
                       id, zone_id, camera_id, rule_id, enabled, data, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       zone_id=excluded.zone_id, camera_id=excluded.camera_id,
                       rule_id=excluded.rule_id, enabled=excluded.enabled,
                       data=excluded.data, updated_at=excluded.updated_at""",
                (
                    binding.id, binding.zone_id, binding.camera_id, binding.rule_id,
                    1 if binding.enabled else 0,
                    _dump(binding.model_dump(mode="json")), binding.updated_at,
                ),
            )
        return binding

    def delete_zone_binding(self, binding_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM zone_bindings WHERE id=?", (binding_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------- 规则状态
    def get_zone_state(self, camera_id: str, rule_id: str) -> ZoneState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM zone_states WHERE camera_id=? AND rule_id=?",
                (camera_id, rule_id),
            ).fetchone()
        return _state_from_row(row) if row is not None else None

    def list_zone_states(self, *, camera_id: str | None = None) -> list[ZoneState]:
        with self._lock:
            if camera_id:
                rows = self._conn.execute(
                    "SELECT data FROM zone_states WHERE camera_id=? ORDER BY updated_at DESC, rule_id",
                    (camera_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT data FROM zone_states ORDER BY updated_at DESC, camera_id, rule_id"
                ).fetchall()
        return [_state_from_row(row) for row in rows]

    def save_zone_state(self, state: ZoneState) -> ZoneState:
        verdict: int | None = None if state.last_verdict is None else (1 if state.last_verdict else 0)
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO zone_states(
                       camera_id, rule_id, zone_id, last_verdict, data, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(camera_id, rule_id) DO UPDATE SET
                       zone_id=excluded.zone_id, last_verdict=excluded.last_verdict,
                       data=excluded.data, updated_at=excluded.updated_at""",
                (
                    state.camera_id, state.rule_id, state.zone_id or "", verdict,
                    _dump(state.model_dump(mode="json")), state.updated_at,
                ),
            )
        return state

    def delete_zone_state(self, camera_id: str, rule_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM zone_states WHERE camera_id=? AND rule_id=?",
                (camera_id, rule_id),
            )
            return cur.rowcount > 0

    def delete_zone_states_for_camera(self, camera_id: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM zone_states WHERE camera_id=?", (camera_id,)
            )
            return int(cur.rowcount or 0)
