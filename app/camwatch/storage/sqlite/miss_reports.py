"""漏报/负样本区间（MissReport）持久化 mixin。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ...models import MissReport
from ...timeutil import iso_to_epoch
from .base import SqliteStore


class MissReportsMixin(SqliteStore):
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
