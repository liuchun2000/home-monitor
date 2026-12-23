"""综合监控看板（dashboard）顺序持久化 mixin。"""

from __future__ import annotations

from ...models import now_iso
from .base import DASHBOARD_MAX_CAMERAS, SqliteStore


class DashboardMixin(SqliteStore):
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
