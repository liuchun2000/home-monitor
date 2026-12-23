"""摄像头（Camera）持久化 mixin：含删除级联（看板/漏报/事件）与运行状态。"""

from __future__ import annotations

from ...models import Camera, Incident
from .base import SqliteStore, _load


class CamerasMixin(SqliteStore):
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
