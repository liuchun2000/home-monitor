"""H 组：评估集汇总 / 导出（纯函数，便于单测；路由只做取数与参数校验）。

指标口径（接口/界面/文档统一）：
- 召回 recall = 人工确认 confirmed / (confirmed + 漏报 missed)；分母为 0 时为 None，
  系统只出数字、不自动判定"是否达标"。
- 误报率 false_positive_rate = false_positive / (confirmed + false_positive)，
  即已裁决样本（确认 + 误报）中的误报占比；未标注/忽略/待复核不计入分母。
- 每路每天误报数 = false_positive / 统计天数；统计天数 = max(1, 时间范围跨度天数)，
  未给时间范围时取全部数据最早/最晚时间跨度（同样至少 1 天）。
- 延迟分位基于事件 evidence 的 analysis_delay_s / vlm_queue_wait_s / vlm_inference_s /
  vlm_elapsed_s；缺失值不参与分位计算。analysis_delay_s 缺失时用 created_ts - ts 回退。
- 人工标注（annotation.label）与机器复核（review_status）是两套语义，互不替代：
  汇总统计按人工标注算，review_failed 单独计数供观察机器复核失败量。
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any

from .models import Incident, MissReport, MissReportKind

LATENCY_KEYS: tuple[str, ...] = (
    "analysis_delay_s",
    "vlm_queue_wait_s",
    "vlm_inference_s",
    "vlm_elapsed_s",
)

# 事件导出列（D3 的 /api/incidents/export.csv 与 H 的评估集导出共用）。
INCIDENT_EXPORT_COLUMNS: list[str] = [
    "id",
    "ts",
    "event_ts",
    "created_ts",
    "camera_id",
    "space_id",
    "rule_id",
    "incident_type",
    "severity",
    "title",
    "detail",
    "annotation_label",
    "annotation_reason",
    "annotation_actor",
    "annotated_ts",
    "note",
    "review_status",
    "is_candidate",
    "arm_mode",
    "confidence",
    "verdict",
    "analysis_delay_s",
    "vlm_queue_wait_s",
    "vlm_inference_s",
    "vlm_elapsed_s",
    "vlm_frames_used",
    "vlm_frames",
    "window_s",
    "window_frames",
    "window_prefetch_frames",
    "window_main_frames",
    "yolo_hits",
    "gates",
    "evidence",
    "clip_path",
    "frame_path",
]

# 评估集导出列：在事件列基础上追加漏报报告字段（单表用 record_type 区分两类记录）。
EVAL_EXPORT_COLUMNS: list[str] = (
    ["record_type"]
    + INCIDENT_EXPORT_COLUMNS
    + ["start_ts", "end_ts", "kind", "reason", "created_by", "report_created_ts"]
)

LABEL_BUCKETS: tuple[str, ...] = (
    "confirmed",
    "false_positive",
    "ignored",
    "needs_review",
    "unreviewed",
)


def _json_str(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _num(value: Any) -> Any:
    """CSV 数值字段：数字原样，None/非法值置空串，布尔不混入数值。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    return ""


def incident_export_row(inc: Incident) -> dict[str, Any]:
    """把一个事件展平成导出行（含人工标注、arm_mode、分层指标、clip 路径与完整 evidence）。"""
    ev = inc.evidence or {}
    ann = inc.annotation
    label = (ann.label if ann is not None else "") or "unreviewed"
    if label not in LABEL_BUCKETS:
        label = "unreviewed"
    clip_path = str(getattr(inc, "clip_path", "") or ev.get("clip_path", "") or "")
    arm_mode = str(ev.get("arm_mode", "") or getattr(inc, "arm_mode", "") or "")
    verdict = ev.get("verdict", "")
    return {
        "id": inc.id,
        "ts": inc.ts,
        "event_ts": inc.event_ts or ev.get("event_ts", ""),
        "created_ts": inc.created_ts or ev.get("created_ts", ""),
        "camera_id": inc.camera_id,
        "space_id": inc.space_id,
        "rule_id": inc.rule_id,
        "incident_type": inc.incident_type,
        "severity": inc.severity,
        "title": inc.title,
        "detail": inc.detail,
        "annotation_label": label,
        "annotation_reason": ann.reason if ann is not None else "",
        "annotation_actor": ann.actor if ann is not None else "",
        "annotated_ts": ann.annotated_ts if ann is not None else "",
        "note": inc.note,
        "review_status": inc.review_status or ev.get("review_status", "") or "",
        "is_candidate": inc.is_candidate,
        "arm_mode": arm_mode,
        "confidence": _num(ev.get("confidence")),
        "verdict": _json_str(verdict),
        "analysis_delay_s": _num(ev.get("analysis_delay_s")),
        "vlm_queue_wait_s": _num(ev.get("vlm_queue_wait_s")),
        "vlm_inference_s": _num(ev.get("vlm_inference_s")),
        "vlm_elapsed_s": _num(ev.get("vlm_elapsed_s")),
        "vlm_frames_used": _num(ev.get("vlm_frames_used")),
        "vlm_frames": _num(ev.get("vlm_frames")),
        "window_s": _num(ev.get("window_s")),
        "window_frames": _num(ev.get("window_frames")),
        "window_prefetch_frames": _num(ev.get("window_prefetch_frames")),
        "window_main_frames": _num(ev.get("window_main_frames")),
        "yolo_hits": _num(ev.get("yolo_hits")),
        "gates": _json_str(ev.get("gates")),
        "evidence": _json_str(ev),
        "clip_path": clip_path,
        "frame_path": inc.frame_path,
    }


def miss_report_export_row(report: MissReport) -> dict[str, Any]:
    """漏报报告 → 评估集表格行（与事件行共用列，空列留空）。"""
    row: dict[str, Any] = {col: "" for col in EVAL_EXPORT_COLUMNS}
    row.update(
        {
            "record_type": "miss_report",
            "id": report.id,
            "camera_id": report.camera_id,
            "rule_id": report.rule_id,
            "start_ts": report.start_ts,
            "end_ts": report.end_ts,
            "kind": report.kind,
            "reason": report.reason,
            "created_by": report.created_by,
            "report_created_ts": report.created_ts,
        }
    )
    return row


def evaluation_export_row(inc: Incident) -> dict[str, Any]:
    """评估集事件行：事件导出列 + record_type=incident（漏报字段留空）。"""
    row: dict[str, Any] = {col: "" for col in EVAL_EXPORT_COLUMNS}
    row["record_type"] = "incident"
    row.update(incident_export_row(inc))
    return row


def percentile(values: list[float], p: float) -> float | None:
    """线性插值分位数（与 numpy.percentile 默认口径一致）；空列表返回 None。"""
    if not values:
        return None
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return round(xs[0], 3)
    k = (len(xs) - 1) * float(p) / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        value = xs[int(k)]
    else:
        value = xs[lo] + (xs[hi] - xs[lo]) * (k - lo)
    return round(value, 3)


def latency_stats(values: list[float]) -> dict[str, Any]:
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return {
        "count": len(clean),
        "p50": percentile(clean, 50),
        "p95": percentile(clean, 95),
    }


def _parse_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _latency_value(inc: Incident, key: str) -> float | None:
    ev = inc.evidence or {}
    value = ev.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if key == "analysis_delay_s" and inc.ts and inc.created_ts:
        a, b = _parse_dt(inc.ts), _parse_dt(inc.created_ts)
        if a is not None and b is not None:
            try:
                return max(0.0, (b - a).total_seconds())
            except TypeError:  # 一个带时区一个不带（脏数据）→ 放弃回退
                return None
    return None


def _new_bucket(key: str) -> dict[str, Any]:
    bucket: dict[str, Any] = {
        "key": key,
        "events": 0,
        "confirmed": 0,
        "false_positive": 0,
        "ignored": 0,
        "needs_review": 0,
        "unreviewed": 0,
        "missed": 0,
        "no_event_intervals": 0,
        "is_candidate": 0,
        "review_failed": 0,
    }
    for k in LATENCY_KEYS:
        bucket[f"_lat_{k}"] = []
    return bucket


def _annotation_label(inc: Incident) -> str:
    ann = inc.annotation
    label = (ann.label if ann is not None else "") or "unreviewed"
    return label if label in LABEL_BUCKETS else "unreviewed"


def _group_key(inc_or_report: Any, group_by: str) -> str:
    if group_by == "rule":
        return str(getattr(inc_or_report, "rule_id", "") or "")
    return str(getattr(inc_or_report, "camera_id", "") or "")


def _finalize(bucket: dict[str, Any], days: float) -> dict[str, Any]:
    confirmed = bucket["confirmed"]
    fp = bucket["false_positive"]
    missed = bucket["missed"]
    decided = confirmed + fp
    recall_denom = confirmed + missed
    return {
        "key": bucket["key"],
        "events": bucket["events"],
        "confirmed": confirmed,
        "false_positive": fp,
        "ignored": bucket["ignored"],
        "needs_review": bucket["needs_review"],
        "unreviewed": bucket["unreviewed"],
        "missed": missed,
        "no_event_intervals": bucket["no_event_intervals"],
        "recall": round(confirmed / recall_denom, 4) if recall_denom > 0 else None,
        "false_positive_rate": round(fp / decided, 4) if decided > 0 else None,
        "false_positive_per_day": round(fp / days, 2) if days > 0 else 0.0,
        "is_candidate": bucket["is_candidate"],
        "review_failed": bucket["review_failed"],
        "latency": {k: latency_stats(bucket[f"_lat_{k}"]) for k in LATENCY_KEYS},
    }


class EvaluationAccumulator:
    """流式评估累加器：逐个事件/漏报报告累加，避免全量读入内存。"""

    def __init__(
        self,
        *,
        group_by: str = "camera",
        from_ts: str = "",
        to_ts: str = "",
    ) -> None:
        self.mode = "rule" if group_by == "rule" else "camera"
        self.from_ts = from_ts or ""
        self.to_ts = to_ts or ""
        self.buckets: dict[str, dict[str, Any]] = {}
        self._stamps: list[datetime] = []

    def bucket_for(self, key: str) -> dict[str, Any]:
        b = self.buckets.get(key)
        if b is None:
            b = _new_bucket(key)
            self.buckets[key] = b
        return b

    def add_incident(self, inc: Incident) -> None:
        b = self.bucket_for(_group_key(inc, self.mode))
        b["events"] += 1
        b[_annotation_label(inc)] += 1
        if inc.is_candidate:
            b["is_candidate"] += 1
        if (inc.review_status or (inc.evidence or {}).get("review_status", "")) == "failed":
            b["review_failed"] += 1
        for k in LATENCY_KEYS:
            value = _latency_value(inc, k)
            if value is not None:
                b[f"_lat_{k}"].append(value)
        dt = _parse_dt(inc.ts)
        if dt is not None:
            self._stamps.append(dt)

    def add_miss_report(self, report: MissReport) -> None:
        b = self.bucket_for(_group_key(report, self.mode))
        if report.kind == MissReportKind.NO_EVENT_INTERVAL.value:
            b["no_event_intervals"] += 1
        else:
            b["missed"] += 1
        for s in (report.start_ts, report.end_ts):
            dt = _parse_dt(s)
            if dt is not None:
                self._stamps.append(dt)

    def days(self) -> float:
        """统计天数：显式时间范围优先；否则用数据最早/最晚时间跨度；至少 1 天。"""
        start = _parse_dt(self.from_ts)
        end = _parse_dt(self.to_ts)
        if start is not None and end is not None:
            try:
                return max(1.0, (end - start).total_seconds() / 86400.0)
            except TypeError:
                return 1.0
        if len(self._stamps) < 2:
            return 1.0
        try:
            span = (max(self._stamps) - min(self._stamps)).total_seconds() / 86400.0
        except TypeError:
            return 1.0
        return max(1.0, span)

    def result(
        self,
        *,
        statuses: list[dict[str, Any]] | None = None,
        queue: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        days = self.days()
        groups = [_finalize(b, days) for b in self.buckets.values()]
        groups.sort(key=lambda g: (-g["events"], g["key"]))

        totals_bucket = _new_bucket("__all__")
        for b in self.buckets.values():
            for key in (
                "events", "confirmed", "false_positive", "ignored", "needs_review",
                "unreviewed", "missed", "no_event_intervals", "is_candidate", "review_failed",
            ):
                totals_bucket[key] += b[key]
            for k in LATENCY_KEYS:
                totals_bucket[f"_lat_{k}"].extend(b[f"_lat_{k}"])
        totals = _finalize(totals_bucket, days)
        totals.pop("key", None)

        return {
            "range": {"from": self.from_ts, "to": self.to_ts, "days": round(days, 2)},
            "group_by": self.mode,
            "totals": totals,
            "latency": totals["latency"],
            "groups": groups,
            "runtime": runtime_snapshot(statuses or [], queue),
        }


def summarize(
    incidents: list[Incident],
    miss_reports: list[MissReport],
    *,
    group_by: str = "camera",
    from_ts: str = "",
    to_ts: str = "",
    statuses: list[dict[str, Any]] | None = None,
    queue: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按摄像头或规则分层汇总评估指标；只输出数字，不自动判定是否达标。"""
    acc = EvaluationAccumulator(group_by=group_by, from_ts=from_ts, to_ts=to_ts)
    for inc in incidents:
        acc.add_incident(inc)
    for report in miss_reports:
        acc.add_miss_report(report)
    return acc.result(statuses=statuses, queue=queue)


def runtime_snapshot(
    statuses: list[dict[str, Any]], queue: dict[str, Any] | None = None
) -> dict[str, Any]:
    """进程启动以来的 VLM 调用/失败/排队快照（运行时累计口径，非时间范围口径）。"""
    cameras: list[dict[str, Any]] = []
    for s in statuses or []:
        calls = int(s.get("vlm_calls") or 0)
        errors = int(s.get("vlm_errors") or 0)
        cameras.append(
            {
                "camera_id": s.get("camera_id", ""),
                "camera_name": s.get("camera_name", ""),
                "vlm_calls": calls,
                "vlm_errors": errors,
                "vlm_error_rate": round(errors / calls, 4) if calls > 0 else None,
                "vlm_retries": int(s.get("vlm_retries") or 0),
                "vlm_hard_failures": int(s.get("vlm_hard_failures") or 0),
                "vlm_inflight": int(s.get("vlm_inflight") or 0),
                "candidates_sent": int(s.get("candidates_sent") or 0),
                "reviews_done": int(s.get("reviews_done") or 0),
                "false_positives": int(s.get("false_positives") or 0),
                "incidents": int(s.get("incidents") or 0),
                "degraded": bool(s.get("degraded")),
            }
        )
    return {
        "note": "进程启动以来累计（非时间范围口径）；排队为全局 VLM 队列当前快照",
        "cameras": cameras,
        "vlm_queue": queue or None,
    }
