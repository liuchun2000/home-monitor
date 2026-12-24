"""事件（Incident）持久化的 SQLite mixin。

存储双轨：``data`` 列保存完整 Incident JSON（含 evidence 与 annotation），使模型字段
增减不破坏读取；供筛选/排序的字段（camera_id、space_id、incident_type、severity、
annotation_label、review_status、is_candidate、ts_epoch）同时落到一等列，检索直接走
这些列与数值时间索引。时间范围优先用 ts_epoch；无法解析为 epoch 的时间串退回
julianday(ts) 比较。

写入由各 ``update_*`` 方法分担：证据图路径、片段路径与元数据、通知策略决策、候选事件
复核结果都原地读-改-写 data 并同步相关一等列；人工标注保留时间线，note 与
annotation.reason 同步以便只读取 note 的客户端看到最新说明。所有写操作在同一把
``self._lock`` 与事务内完成。
"""

from __future__ import annotations

from typing import Any, Iterator

from ...models import AnnotationEvent, Incident, IncidentAnnotation, now_iso
from ...timeutil import iso_to_epoch
from .base import SqliteStore, _load


class IncidentsMixin(SqliteStore):
    """事件落库、检索、标注/复核与证据/片段回填（由 ``Database`` 组合）。"""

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
            item.note = reason  # note 与标注说明保持同步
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
        """把通知策略决策写回事件的 evidence.notify_decision。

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
        """后台证据保存完成后回填证据图路径与选帧依据。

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
        """事件触发录像编码完成后回填片段路径与元数据。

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
        """把先发的候选事件更新为最终复核结果（confirmed / false_positive）。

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
            # 一等字段与 evidence 副本同步；缺字段时由默认值兜底。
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
        """构建检索 WHERE 子句。

        时间范围优先按 ``ts_epoch`` 数值列比较（走索引）；仅当输入的 ISO 串无法
        解析为 epoch（历史 UTC/本地混存格式）时回退 ``julianday(ts)`` 比较，
        避免可用索引时做全表字符串转换。
        """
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
                # (ts_epoch, id) 复合 keyset 游标：同一秒多条事件时靠 id 定序，
                # 单用 ts_epoch < ? 会漏行，OFFSET 分页又会在块间写入时漂移。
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
