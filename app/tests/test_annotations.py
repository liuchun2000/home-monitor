"""B 组事件标注自测：状态+说明+处理人+时间线、note 兼容、批量标注、API 校验。

覆盖：
  - 标注写入（label/reason/actor/annotated_ts/history）且同步 note；
  - note 兼容：只改 note 同步 annotation.reason（不追加时间线）；
  - 旧数据只有 note → 读取时视为 unreviewed + reason=note；
  - 时间线读取（annotations 表 + history 回退）；
  - 批量标注忽略不存在 id；删除事件一并清理 annotations；
  - API：PATCH annotation / GET annotations / batch-annotate / 非法 label 400 / 404。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.db import Database  # noqa: E402
from camwatch.models import (  # noqa: E402
    AnnotationLabel,
    Incident,
    IncidentAnnotation,
)


def make_incident(cam: str = "cam1", **kw: object) -> Incident:
    base = dict(
        camera_id=cam, rule_id="fall", incident_type="fall",
        severity="warning", title="测试事件",
    )
    base.update(kw)  # type: ignore[arg-type]
    return Incident(**base)  # type: ignore[arg-type]


def _db() -> Database:
    tmp = tempfile.mkdtemp(prefix="camwatch-ann-")
    return Database(str(Path(tmp) / "ann.db"))


def test_annotation_write_and_history() -> None:
    db = _db()
    inc = db.add_incident(make_incident())
    item = db.update_incident_annotation(inc.id, AnnotationLabel.CONFIRMED.value, "确认家人摔倒", "爸爸")
    assert item is not None and item.annotation is not None
    assert item.annotation.label == "confirmed"
    assert item.annotation.reason == "确认家人摔倒"
    assert item.annotation.actor == "爸爸"
    assert item.annotation.annotated_ts
    assert len(item.annotation.history) == 1
    assert item.note == "确认家人摔倒", "note 应与标注说明同步"
    # 再改一次 → 时间线追加
    item2 = db.update_incident_annotation(inc.id, AnnotationLabel.FALSE_POSITIVE.value, "是毯子", "妈妈")
    assert item2 is not None and item2.annotation is not None
    assert len(item2.annotation.history) == 2
    assert item2.annotation.label == "false_positive"
    assert item2.note == "是毯子"
    # 从库重新读取一致
    again = db.get_incident(inc.id)
    assert again is not None and again.annotation is not None
    assert again.annotation.label == "false_positive"
    assert len(again.annotation.history) == 2
    print("PASS: 标注写入 + 时间线追加 + note 同步")


def test_note_compat_sync() -> None:
    db = _db()
    inc = db.add_incident(make_incident())
    db.update_incident_annotation(inc.id, AnnotationLabel.CONFIRMED.value, "确认", "a")
    item = db.update_incident_note(inc.id, "补一句备注")
    assert item is not None and item.annotation is not None
    assert item.annotation.reason == "补一句备注", "改 note 应同步 annotation.reason"
    assert len(item.annotation.history) == 1, "note 兼容更新不追加时间线"
    print("PASS: note 兼容更新同步标注说明且不污染时间线")


def test_legacy_note_read_as_unreviewed() -> None:
    """旧数据只有 note：读取时 annotation 视为 unreviewed + reason=note。"""
    inc = make_incident(note="旧备注")
    assert inc.annotation is not None
    assert inc.annotation.label == "unreviewed"
    assert inc.annotation.reason == "旧备注"
    # 无 note 时保持 None
    assert make_incident().annotation is None
    print("PASS: 旧 note 读取为 unreviewed 标注视图")


def test_annotations_timeline_and_batch() -> None:
    db = _db()
    a = db.add_incident(make_incident())
    b = db.add_incident(make_incident())
    db.update_incident_annotation(a.id, AnnotationLabel.CONFIRMED.value, "真", "u")
    db.update_incident_annotation(a.id, AnnotationLabel.IGNORED.value, "已处理", "u")
    tl = db.list_incident_annotations(a.id)
    assert [e.label for e in tl] == ["confirmed", "ignored"]
    # 批量标注：包含不存在的 id
    updated = db.batch_annotate_incidents([a.id, b.id, "missing"], AnnotationLabel.NEEDS_REVIEW.value, "待复盘", "ops")
    assert {x.id for x in updated} == {a.id, b.id}
    rb = db.get_incident(b.id)
    assert rb is not None and rb.annotation is not None and rb.annotation.label == "needs_review"
    assert len(db.list_incident_annotations(a.id)) == 3
    # 删除清理 annotations 行
    db.delete_incident(a.id)
    with db._lock:
        n = db._conn.execute("SELECT COUNT(*) AS n FROM annotations WHERE incident_id=?", (a.id,)).fetchone()["n"]
    assert n == 0, "删除事件应清理标注时间线"
    print("PASS: 时间线读取 / 批量标注忽略缺失 / 删除清理 annotations")


def test_api_annotation_endpoints() -> None:
    os.environ["CAMWATCH_STUB"] = "1"
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app
    from camwatch.config import Settings

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-ann-api-"))
    settings = Settings(
        db_path=str(tmp / "a.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"), auto_start=True,
        stream_buffer_s=0.0, mqtt_enabled=False,
    )
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))

    # 直接往 db 塞一条事件（避免等待管道产出）
    inc = state.db.add_incident(make_incident(cam="camX"))
    iid = inc.id

    r = client.patch(f"/api/incidents/{iid}/annotation",
                     json={"label": "confirmed", "reason": "真事件", "actor": "爸爸"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["annotation"]["label"] == "confirmed"
    assert body["annotation"]["reason"] == "真事件"
    assert body["note"] == "真事件", "旧 note 字段应同步"

    r = client.get(f"/api/incidents/{iid}/annotations")
    assert r.status_code == 200 and len(r.json()) == 1

    # 批量标注
    inc2 = state.db.add_incident(make_incident(cam="camX"))
    r = client.post("/api/incidents/batch-annotate",
                    json={"ids": [iid, inc2.id, "nope"], "label": "ignored", "reason": "", "actor": "妈妈"})
    assert r.status_code == 200 and r.json()["updated"] == 2, r.text

    # 非法 label → 400
    r = client.patch(f"/api/incidents/{iid}/annotation", json={"label": "bogus"})
    assert r.status_code == 400, f"非法 label 应 400，实际 {r.status_code}"

    # 不存在事件 → 404
    r = client.patch("/api/incidents/missing/annotation", json={"label": "confirmed"})
    assert r.status_code == 404
    r = client.get("/api/incidents/missing/annotations")
    assert r.status_code == 404

    # note 兼容端点仍可用
    r = client.patch(f"/api/incidents/{iid}/note", json={"note": "改备注"})
    assert r.status_code == 200 and r.json()["note"] == "改备注"

    state.shutdown()
    print("PASS: 标注 API（PATCH/时间线/批量/校验/404/note 兼容）")


def main() -> None:
    test_annotation_write_and_history()
    test_note_compat_sync()
    test_legacy_note_read_as_unreviewed()
    test_annotations_timeline_and_batch()
    test_api_annotation_endpoints()
    print("ALL PASS: B 组事件标注")


if __name__ == "__main__":
    main()
