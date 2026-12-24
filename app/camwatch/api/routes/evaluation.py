"""路由域：evaluation（漏报报告、分层评估汇总与评估集导出）。"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ...evaluation import (
    EVAL_EXPORT_COLUMNS,
    EvaluationAccumulator,
    evaluation_export_row,
    miss_report_export_row,
)
from ...models import MissReport, MissReportKind
from ...timeutil import now_local
from ..state import StateDep
from ._common import _check_time_range, _time_bound

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


class MissReportIn(BaseModel):
    camera_id: str
    rule_id: str = Field(default="", max_length=64)
    start_ts: str
    end_ts: str
    kind: str = Field(default=MissReportKind.MISSED.value, max_length=32)
    reason: str = Field(default="", max_length=1000)
    created_by: str = Field(default="", max_length=64)



def _miss_report_kinds() -> set[str]:
    return {e.value for e in MissReportKind}



@router.post("/evaluation/miss-reports", response_model=MissReport)
def create_miss_report(payload: MissReportIn, st: StateDep) -> MissReport:
    """标记漏报 / 负样本区间：框选"这段时间发生了 X 但系统没报"。"""
    if st.db.get_camera(payload.camera_id) is None:
        raise HTTPException(404, "摄像头不存在")
    if payload.kind not in _miss_report_kinds():
        raise HTTPException(
            400, f"未知区间类型: {payload.kind}（可选 {sorted(_miss_report_kinds())}）"
        )
    rule_id = payload.rule_id.strip()
    if rule_id and st.db.get_rule(rule_id) is None:
        raise HTTPException(400, f"规则不存在: {rule_id}")
    start_ts = _time_bound(payload.start_ts)
    end_ts = _time_bound(payload.end_ts, end_of_day=True)
    if not start_ts or not end_ts:
        raise HTTPException(400, "开始/结束时间不能为空")
    try:
        if datetime.fromisoformat(end_ts) <= datetime.fromisoformat(start_ts):
            raise HTTPException(400, "结束时间必须晚于开始时间")
    except ValueError as exc:
        raise HTTPException(400, f"时间格式不合法: {exc}") from exc
    report = MissReport(
        camera_id=payload.camera_id,
        rule_id=rule_id,
        start_ts=start_ts,
        end_ts=end_ts,
        kind=payload.kind,
        reason=payload.reason.strip(),
        created_by=payload.created_by.strip(),
    )
    return st.db.add_miss_report(report)



@router.get("/evaluation/miss-reports", response_model=list[MissReport])
def list_miss_reports(
    st: StateDep,
    camera_id: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
) -> list[MissReport]:
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    return st.db.list_miss_reports(
        from_ts=from_ts or None, to_ts=to_ts or None, camera_id=camera_id or None
    )



@router.delete("/evaluation/miss-reports/{report_id}")
def delete_miss_report(report_id: str, st: StateDep) -> dict[str, bool]:
    if not st.db.delete_miss_report(report_id):
        raise HTTPException(404, "漏报记录不存在")
    return {"ok": True}



@router.get("/evaluation/summary")
def evaluation_summary(
    st: StateDep,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    group_by: str = Query(default="camera"),
) -> dict[str, Any]:
    """分层评估指标：确认/误报/漏报、召回、延迟分位、进程运行态快照。"""
    if group_by not in {"camera", "rule"}:
        raise HTTPException(400, "group_by 仅支持 camera / rule")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    acc = EvaluationAccumulator(
        group_by=group_by, from_ts=from_ts or "", to_ts=to_ts or ""
    )
    for inc in st.db.iter_incidents(from_ts=from_ts or None, to_ts=to_ts or None):
        acc.add_incident(inc)
    for report in st.db.list_miss_reports(from_ts=from_ts or None, to_ts=to_ts or None):
        acc.add_miss_report(report)
    statuses: list[dict[str, Any]] = []
    try:
        statuses = [s.model_dump() for s in st.supervisor.all_status()]
    except Exception as exc:  # noqa: BLE001 - 运行态快照失败不影响历史指标
        logger.warning("评估汇总读取运行态失败: %s", exc)
    queue = st.vlm_executor.stats() if st.vlm_executor is not None else None
    return acc.result(statuses=statuses, queue=queue)



@router.get("/evaluation/export")
def evaluation_export(
    st: StateDep,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    format: str = Query(default="csv"),
) -> Response:
    """导出评估集：事件（含标注/arm_mode/分层指标/clip 路径）+ 漏报报告；支持 csv/jsonl。"""
    fmt = (format or "").strip().lower()
    if fmt not in {"csv", "jsonl"}:
        raise HTTPException(400, "format 仅支持 csv / jsonl")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    # 单次最多导出 5000 条事件，避免大区间一次性物化；漏报报告不受此上限。
    # X-Export-Total 报全量条数，X-Export-Truncated 标记事件是否因上限被截断。
    limit = 5000
    incidents, total = st.db.search_incidents(
        from_ts=from_ts or None,
        to_ts=to_ts or None,
        page=1,
        page_size=limit,
        sort="ts_desc",
    )
    misses = st.db.list_miss_reports(from_ts=from_ts or None, to_ts=to_ts or None)
    stamp = now_local().strftime("%Y%m%d-%H%M")
    headers = {
        "Content-Disposition": f'attachment; filename="camwatch-eval-{stamp}.{fmt}"',
        "X-Export-Total": str(total + len(misses)),
        "X-Export-Truncated": "1" if total > len(incidents) else "0",
    }
    if fmt == "jsonl":
        # 事件与漏报报告合并在同一份流里，用 record_type 区分两类记录。
        lines: list[str] = []
        for inc in incidents:
            payload = {"record_type": "incident", **inc.model_dump(mode="json")}
            lines.append(json.dumps(payload, ensure_ascii=False, default=str))
        for report in misses:
            payload = {"record_type": "miss_report", **report.model_dump(mode="json")}
            lines.append(json.dumps(payload, ensure_ascii=False, default=str))
        return Response(
            content="\n".join(lines) + ("\n" if lines else ""),
            media_type="application/x-ndjson; charset=utf-8",
            headers=headers,
        )
    buf = io.StringIO()
    # UTF-8 BOM 让 Excel 直接打开 CSV 时按 UTF-8 解码中文表头与内容。
    buf.write("\ufeff")
    writer = csv.DictWriter(
        buf, fieldnames=EVAL_EXPORT_COLUMNS, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for inc in incidents:
        writer.writerow(evaluation_export_row(inc))
    for report in misses:
        writer.writerow(miss_report_export_row(report))
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)

