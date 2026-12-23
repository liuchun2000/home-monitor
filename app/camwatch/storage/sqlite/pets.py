"""SQLite 宠物仓储（M4，可选仓储能力 PetRepository）：档案 / 状态 / 状态事件。

表结构（schema v4）：
  - ``pets``：档案 JSON + 空间/物种索引列；
  - ``pet_states``：每个档案一条当前状态（state / last_seen_epoch 索引列）；
  - ``pet_events``：状态转换事件（pet_lost / pet_returned），按档案/空间与时间倒序查。
"""

from __future__ import annotations

from typing import Any

from ...models import PetEvent, PetProfile, PetState
from ...timeutil import iso_to_epoch
from .base import SqliteStore, _dump, _load

_PET_EVENT_LIMIT_MAX = 1000


def _pet_from_row(row: Any) -> PetProfile:
    return PetProfile.model_validate(_load(row["data"], {}))


def _pet_state_from_row(row: Any) -> PetState:
    return PetState.model_validate(_load(row["data"], {}))


def _pet_event_from_row(row: Any) -> PetEvent:
    return PetEvent.model_validate(_load(row["data"], {}))


class PetsMixin(SqliteStore):
    """宠物档案、存在状态与状态事件的 SQLite 实现（PetRepository 可选能力）。"""

    # ------------------------------------------------------------- 档案
    def list_pets(self, space_id: str | None = None) -> list[PetProfile]:
        with self._lock:
            if space_id:
                rows = self._conn.execute(
                    "SELECT data FROM pets WHERE space_id=? ORDER BY updated_at DESC, id",
                    (space_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT data FROM pets ORDER BY updated_at DESC, id"
                ).fetchall()
        return [_pet_from_row(row) for row in rows]

    def get_pet(self, pet_id: str) -> PetProfile | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM pets WHERE id=?", (pet_id,)
            ).fetchone()
        return _pet_from_row(row) if row is not None else None

    def save_pet(self, pet: PetProfile) -> PetProfile:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO pets(id, space_id, species, data, updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       space_id=excluded.space_id, species=excluded.species,
                       data=excluded.data, updated_at=excluded.updated_at""",
                (
                    pet.id, pet.space_id, pet.species,
                    _dump(pet.model_dump(mode="json")), pet.updated_at,
                ),
            )
        return pet

    def delete_pet(self, pet_id: str) -> bool:
        """删除档案并级联清掉其状态与状态事件（与摄像头删除的级联清理口径一致）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM pet_states WHERE pet_id=?", (pet_id,))
            self._conn.execute("DELETE FROM pet_events WHERE pet_id=?", (pet_id,))
            cur = self._conn.execute("DELETE FROM pets WHERE id=?", (pet_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------- 状态
    def list_pet_states(self, space_id: str | None = None) -> list[PetState]:
        with self._lock:
            if space_id:
                rows = self._conn.execute(
                    "SELECT data FROM pet_states WHERE space_id=? ORDER BY updated_at DESC, pet_id",
                    (space_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT data FROM pet_states ORDER BY updated_at DESC, pet_id"
                ).fetchall()
        return [_pet_state_from_row(row) for row in rows]

    def get_pet_state(self, pet_id: str) -> PetState | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM pet_states WHERE pet_id=?", (pet_id,)
            ).fetchone()
        return _pet_state_from_row(row) if row is not None else None

    def save_pet_state(self, state: PetState) -> PetState:
        epoch = iso_to_epoch(state.last_seen_ts)
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO pet_states(pet_id, space_id, state, last_seen_epoch, data, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(pet_id) DO UPDATE SET
                       space_id=excluded.space_id, state=excluded.state,
                       last_seen_epoch=excluded.last_seen_epoch,
                       data=excluded.data, updated_at=excluded.updated_at""",
                (
                    state.pet_id, state.space_id, state.state, epoch,
                    _dump(state.model_dump(mode="json")), state.updated_at,
                ),
            )
        return state

    def delete_pet_state(self, pet_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM pet_states WHERE pet_id=?", (pet_id,))

    # ------------------------------------------------------------- 状态事件
    def add_pet_event(self, event: PetEvent) -> PetEvent:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO pet_events(
                       id, pet_id, space_id, event_type, ts, ts_epoch, data)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    event.id, event.pet_id, event.space_id, event.event_type,
                    event.ts, iso_to_epoch(event.ts),
                    _dump(event.model_dump(mode="json")),
                ),
            )
        return event

    def list_pet_events(
        self,
        *,
        pet_id: str | None = None,
        space_id: str | None = None,
        limit: int = 100,
    ) -> list[PetEvent]:
        limit_n = max(1, min(int(limit), _PET_EVENT_LIMIT_MAX))
        clauses: list[str] = []
        params: list[Any] = []
        if pet_id:
            clauses.append("pet_id=?")
            params.append(pet_id)
        if space_id:
            clauses.append("space_id=?")
            params.append(space_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit_n)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT data FROM pet_events {where} ORDER BY ts_epoch DESC, rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [_pet_event_from_row(row) for row in rows]

    def delete_pet_events(self, pet_id: str) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM pet_events WHERE pet_id=?", (pet_id,))
            return int(cur.rowcount or 0)
