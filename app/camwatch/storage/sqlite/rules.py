"""事件规则（EventRule）持久化 mixin。"""

from __future__ import annotations

from ...models import EventRule
from .base import SqliteStore, _load


class RulesMixin(SqliteStore):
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
