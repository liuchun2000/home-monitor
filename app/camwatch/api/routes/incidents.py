"""路由域：incidents（事件检索、标注、复核、回放、导出与删除）。"""
from __future__ import annotations

import csv
import io
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ...evaluation import INCIDENT_EXPORT_COLUMNS, incident_export_row
from ...models import AnnotationEvent, AnnotationLabel, Incident
from ...recording import resolve_clip_path
from ...timeutil import now_local
from ..state import StateDep
from ._common import _check_time_range, _time_bound

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _cleanup_evidence_files(items: list[Incident], clips_dir: str | None = None) -> None:
    """删除已删事件对应的证据图与录像片段；文件缺失不应影响事件删除本身。"""
    for item in items:
        if item.frame_path:
            try:
                Path(item.frame_path).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("事件已删除，但证据图清理失败 %s: %s", item.frame_path, exc)
        if not clips_dir:
            continue
        # 先按 DB 记录的 clip_path 清理；再按 <camera_id>/<incident_id>.mp4 约定兜底，
        # 避免 clip_path 为空/丢失时留下有文件无引用的孤儿片段。
        targets: list[tuple[str, Path]] = []
        if item.clip_path:
            resolved = resolve_clip_path(clips_dir, item.clip_path)
            if resolved is not None:
                targets.append((item.clip_path, resolved))
        if item.camera_id and item.id:
            fallback_rel = f"{item.camera_id}/{item.id}.mp4"
            fallback = resolve_clip_path(clips_dir, fallback_rel)
            if fallback is not None and all(p != fallback for _, p in targets):
                targets.append((fallback_rel, fallback))
        for rel, clip in targets:
            try:
                clip.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("事件已删除，但录像片段清理失败 %s: %s", rel, exc)


def _clear_all_clips(clips_dir: str | None) -> None:
    """清空全部事件时删除 clips_dir 下所有回放片段（含无事件引用的孤儿/临时片段）。"""
    if not clips_dir:
        return
    base = Path(clips_dir)
    if not base.is_dir():
        return
    try:
        files = list(base.rglob("*.mp4"))
    except OSError as exc:
        logger.warning("清空事件时遍历录像片段失败 %s: %s", base, exc)
        return
    for path in files:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清空事件时录像片段清理失败 %s: %s", path, exc)
    # 顺手移除清理后空掉的摄像头子目录（保留 clips_dir 本身）。
    try:
        dirs = sorted((d for d in base.rglob("*") if d.is_dir()), key=lambda d: len(d.parts), reverse=True)
    except OSError:
        dirs = []
    for d in dirs:
        try:
            d.rmdir()
        except OSError:
            pass



@router.get("/incidents", response_model=list[Incident])
def list_incidents(
    st: StateDep,
    camera_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[Incident]:
    return st.db.list_incidents(camera_id=camera_id, limit=limit)



def _check_optional_annotation_label(label: str | None) -> str | None:
    if not label:
        return None
    _check_annotation_label(label)
    return label



@router.get("/incidents/search")
def search_incidents(
    st: StateDep,
    camera_id: str | None = None,
    space_id: str | None = None,
    incident_type: str | None = None,
    severity: str | None = None,
    annotation_label: str | None = None,
    review_status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort: str = Query(default="ts_desc"),
) -> dict[str, Any]:
    """事件检索：按时间/类型/级别/空间/标注/机器复核状态筛选并分页。"""
    if sort not in {"ts_desc", "ts_asc"}:
        raise HTTPException(400, "sort 仅支持 ts_desc / ts_asc")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    label = _check_optional_annotation_label(annotation_label)
    items, total = st.db.search_incidents(
        camera_id=camera_id or None,
        space_id=space_id or None,
        incident_type=incident_type or None,
        severity=severity or None,
        annotation_label=label,
        review_status=review_status or None,
        from_ts=from_ts,
        to_ts=to_ts,
        page=page,
        page_size=page_size,
        sort=sort,
    )
    return {"items": items, "total": total, "page": page, "page_size": page_size}



@router.get("/incidents/export.csv")
def export_incidents_csv(
    st: StateDep,
    camera_id: str | None = None,
    space_id: str | None = None,
    incident_type: str | None = None,
    severity: str | None = None,
    annotation_label: str | None = None,
    review_status: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    sort: str = Query(default="ts_desc"),
) -> Response:
    """按筛选条件导出事件 CSV（上限 5000 行；超出时响应头 X-Export-Truncated=1）。"""
    if sort not in {"ts_desc", "ts_asc"}:
        raise HTTPException(400, "sort 仅支持 ts_desc / ts_asc")
    from_ts = _time_bound(from_)
    to_ts = _time_bound(to, end_of_day=True)
    _check_time_range(from_ts, to_ts)
    label = _check_optional_annotation_label(annotation_label)
    limit = 5000
    items, total = st.db.search_incidents(
        camera_id=camera_id or None,
        space_id=space_id or None,
        incident_type=incident_type or None,
        severity=severity or None,
        annotation_label=label,
        review_status=review_status or None,
        from_ts=from_ts,
        to_ts=to_ts,
        page=1,
        page_size=limit,
        sort=sort,
    )
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM：Excel 直接打开中文不乱码
    writer = csv.DictWriter(
        buf, fieldnames=INCIDENT_EXPORT_COLUMNS, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    for item in items:
        writer.writerow(incident_export_row(item))
    stamp = now_local().strftime("%Y%m%d-%H%M")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="camwatch-incidents-{stamp}.csv"',
            "X-Export-Total": str(total),
            "X-Export-Truncated": "1" if total > len(items) else "0",
        },
    )



class IncidentNoteIn(BaseModel):
    note: str = Field(default="", max_length=2000)



class IncidentIdsIn(BaseModel):
    """批量删除：客户端勾选的事件 id 列表（不存在的 id 会被忽略）。"""
    ids: list[str] = Field(default_factory=list)



@router.patch("/incidents/{incident_id}/note", response_model=Incident)
def update_incident_note(
    incident_id: str, payload: IncidentNoteIn, st: StateDep
) -> Incident:
    item = st.db.update_incident_note(incident_id, payload.note.strip())
    if item is None:
        raise HTTPException(404, "事件不存在")
    return item



class IncidentAnnotationIn(BaseModel):
    label: str = Field(default="unreviewed", max_length=32)
    reason: str = Field(default="", max_length=2000)
    actor: str = Field(default="", max_length=64)



class IncidentBatchAnnotateIn(IncidentAnnotationIn):
    ids: list[str] = Field(default_factory=list)



def _check_annotation_label(label: str) -> None:
    valid = {e.value for e in AnnotationLabel}
    if label not in valid:
        raise HTTPException(400, f"未知标注状态: {label}（可选 {sorted(valid)}）")



@router.patch("/incidents/{incident_id}/annotation", response_model=Incident)
def update_incident_annotation(
    incident_id: str, payload: IncidentAnnotationIn, st: StateDep
) -> Incident:
    _check_annotation_label(payload.label)
    item = st.db.update_incident_annotation(
        incident_id, payload.label, payload.reason.strip(), payload.actor.strip()
    )
    if item is None:
        raise HTTPException(404, "事件不存在")
    return item



@router.get("/incidents/{incident_id}/annotations", response_model=list[AnnotationEvent])
def get_incident_annotations(incident_id: str, st: StateDep) -> list[AnnotationEvent]:
    if st.db.get_incident(incident_id) is None:
        raise HTTPException(404, "事件不存在")
    return st.db.list_incident_annotations(incident_id)



@router.post("/incidents/batch-annotate")
def batch_annotate_incidents(
    payload: IncidentBatchAnnotateIn, st: StateDep
) -> dict[str, Any]:
    """批量标注（先勾选多条事件再统一设状态/说明/处理人）。"""
    _check_annotation_label(payload.label)
    updated = st.db.batch_annotate_incidents(
        payload.ids, payload.label, payload.reason.strip(), payload.actor.strip()
    )
    return {"ok": True, "updated": len(updated)}



@router.post("/incidents/batch-delete")
def batch_delete_incidents(payload: IncidentIdsIn, st: StateDep) -> dict[str, Any]:
    """按 id 批量删除事件并清理各自证据图/片段，返回实际删除条数。"""
    removed = st.db.delete_incidents(payload.ids)
    _cleanup_evidence_files(removed, st.settings.clips_dir)
    return {"ok": True, "deleted": len(removed)}



@router.delete("/incidents")
def clear_incidents(st: StateDep) -> dict[str, Any]:
    """清空全部事件并清理证据图及 clips_dir 下全部回放片段，返回实际删除条数。"""
    removed = st.db.clear_incidents()
    _cleanup_evidence_files(removed, st.settings.clips_dir)
    _clear_all_clips(st.settings.clips_dir)
    return {"ok": True, "deleted": len(removed)}



@router.delete("/incidents/{incident_id}")
def delete_incident(incident_id: str, st: StateDep) -> dict[str, bool]:
    item = st.db.delete_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    # 证据图与片段一并清理；文件缺失不影响删除事件本身。
    _cleanup_evidence_files([item], st.settings.clips_dir)
    return {"ok": True}



@router.get("/incidents/{incident_id}/frame")
def incident_frame(incident_id: str, st: StateDep) -> FileResponse:
    item = st.db.get_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    path = Path(item.frame_path or "")
    if not item.frame_path or not path.exists():
        raise HTTPException(404, "该事件没有证据图")
    return FileResponse(path, media_type="image/jpeg")



def _parse_byte_range(header: str, size: int) -> tuple[int, int]:
    """解析单段 Range: bytes=start-end；非法抛 416（响应带 Content-Range: bytes */size）。"""
    def bad() -> HTTPException:
        return HTTPException(
            416, "Range 不满足", headers={"Content-Range": f"bytes */{size}"}
        )

    text = (header or "").strip()
    if not text.lower().startswith("bytes="):
        raise bad()
    spec = text.split("=", 1)[1].split(",", 1)[0].strip()
    if "-" not in spec:
        raise bad()
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:  # bytes=-N：最后 N 字节
            length = int(end_s)
            if length <= 0:
                raise bad()
            start = max(0, size - length)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        raise bad() from None
    if start < 0 or start >= size or end < start:
        raise bad()
    end = min(end, size - 1)
    return start, end



@router.get("/incidents/{incident_id}/clip")
def incident_clip(incident_id: str, request: Request, st: StateDep) -> Response:
    """D2：回放事件触发录像片段（video/mp4）；支持单段 Range 以便前端拖动。"""
    item = st.db.get_incident(incident_id)
    if item is None:
        raise HTTPException(404, "事件不存在")
    if not item.clip_path:
        raise HTTPException(404, "该事件没有录像片段")
    path = resolve_clip_path(st.settings.clips_dir, item.clip_path)
    if path is None or not path.exists() or not path.is_file():
        raise HTTPException(404, "录像片段文件不存在（可能已被保留策略清理）")
    size = path.stat().st_size
    range_header = request.headers.get("range")
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    if range_header:
        start, end = _parse_byte_range(range_header, size)
        with path.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read(end - start + 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(len(chunk))
        return Response(content=chunk, status_code=206, media_type="video/mp4", headers=headers)
    return FileResponse(path, media_type="video/mp4", headers=headers)

