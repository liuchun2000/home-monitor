"""空间（Space）持久化 mixin。"""

from __future__ import annotations

from ...models import Space
from .base import SqliteStore


class SpacesMixin(SqliteStore):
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
