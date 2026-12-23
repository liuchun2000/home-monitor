"""规则冷却（cooldowns）持久化 mixin：墙上时间戳，跨 worker / 重启恢复。"""

from __future__ import annotations

import time

from .base import SqliteStore


class CooldownsMixin(SqliteStore):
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
