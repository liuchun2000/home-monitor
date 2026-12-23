"""第 2 波自测：D3 事件检索/分页/导出 + H 评估集/漏报/分层指标。

运行：
    cd app && .venv/bin/python tests/test_search_eval.py

覆盖：
  - DB 检索：时间/类型/级别/空间/标注/机器复核筛选、分页、排序、旧 note-only 归入 unreviewed；
  - 评估纯函数：分位数、召回/误报率/每天误报、分层（摄像头/规则）、延迟分位回退、运行态快照；
  - HTTP：/api/incidents/search 分页与 400 校验、/api/incidents/export.csv（BOM/筛选/表头）；
  - HTTP：漏报区间 CRUD 与校验、/api/evaluation/summary、/api/evaluation/export（csv/jsonl）。
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["CAMWATCH_STUB"] = "1"

from camwatch.db import Database  # noqa: E402
from camwatch.evaluation import percentile, summarize  # noqa: E402
from camwatch.models import (  # noqa: E402
    AnnotationLabel,
    Incident,
    IncidentAnnotation,
    MissReport,
)
from camwatch.timeutil import normalize_time_bound  # noqa: E402


def make_incident(**kw: object) -> Incident:
    base: dict[str, object] = dict(
        camera_id="camA",
        space_id="s1",
        rule_id="fall",
        incident_type="fall",
        severity="high",
        title="测试事件",
        ts="2026-12-20T10:00:00+08:00",
    )
    base.update(kw)
    return Incident(**base)  # type: ignore[arg-type]


def make_miss(**kw: object) -> MissReport:
    base: dict[str, object] = dict(
        camera_id="camA",
        rule_id="fall",
        start_ts="2026-12-20T11:00:00+08:00",
        end_ts="2026-12-20T12:00:00+08:00",
        kind="missed",
        reason="测试漏报",
    )
    base.update(kw)
    return MissReport(**base)  # type: ignore[arg-type]


def test_db_search_filters_paging_sort() -> None:
    tmp = tempfile.mkdtemp(prefix="camwatch-search-")
    db = Database(str(Path(tmp) / "s.db"))
    i1 = db.add_incident(make_incident(
        camera_id="camA", space_id="s1", rule_id="fall", incident_type="fall",
        severity="critical", ts="2026-12-18T10:00:00+08:00", title="i1",
    ))
    db.update_incident_annotation(i1.id, AnnotationLabel.CONFIRMED.value, "确认", "甲")
    i2 = db.add_incident(make_incident(
        camera_id="camA", space_id="s1", rule_id="stranger", incident_type="stranger",
        severity="high", ts="2026-12-19T10:00:00+08:00", title="i2",
    ))
    db.update_incident_annotation(i2.id, AnnotationLabel.FALSE_POSITIVE.value, "误报", "乙")
    # 旧数据：只有 note、无 annotation → 读取归一为 unreviewed，筛选 unreviewed 应命中
    db.add_incident(make_incident(
        camera_id="camB", space_id="s2", rule_id="fall", incident_type="fall",
        severity="critical", ts="2026-12-20T10:00:00+08:00", title="i3", note="旧备注",
    ))
    # 历史 UTC 时间串：2026-12-20T02:30Z = 本地 10:30，应排在 10:00 之前
    db.add_incident(make_incident(
        camera_id="camB", space_id="s2", rule_id="water_leak", incident_type="water_leak",
        severity="critical", ts="2026-12-20T02:30:00+00:00", title="i4",
        review_status="confirmed", is_candidate=True,
    ))

    items, total = db.search_incidents(page=1, page_size=10)
    assert total == 4 and [x.title for x in items] == ["i4", "i3", "i2", "i1"], [x.title for x in items]

    assert db.search_incidents(camera_id="camA")[1] == 2
    assert db.search_incidents(space_id="s1")[1] == 2
    assert db.search_incidents(incident_type="fall")[1] == 2
    assert db.search_incidents(severity="high")[1] == 1
    assert db.search_incidents(annotation_label="confirmed")[1] == 1
    assert db.search_incidents(annotation_label="false_positive")[1] == 1
    # unreviewed 应包含 i3（旧 note-only）与 i4（无标注）
    unrev, unrev_total = db.search_incidents(annotation_label="unreviewed")
    assert unrev_total == 2 and {x.title for x in unrev} == {"i3", "i4"}, [x.title for x in unrev]
    assert db.search_incidents(review_status="confirmed")[1] == 1

    # 分页与排序
    p1, total1 = db.search_incidents(page=1, page_size=2)
    p2, total2 = db.search_incidents(page=2, page_size=2)
    assert total1 == total2 == 4
    assert [x.title for x in p1] == ["i4", "i3"] and [x.title for x in p2] == ["i2", "i1"]
    asc, _ = db.search_incidents(page=1, page_size=2, sort="ts_asc")
    assert [x.title for x in asc] == ["i1", "i2"]

    # 时间范围：跨 UTC/本地混存靠 julianday 正确比较
    from_ts = normalize_time_bound("2026-12-19T00:00")
    to_ts = normalize_time_bound("2026-12-20", end_of_day=True)
    ranged, ranged_total = db.search_incidents(from_ts=from_ts, to_ts=to_ts)
    assert ranged_total == 3 and {x.title for x in ranged} == {"i2", "i3", "i4"}, [x.title for x in ranged]
    day, day_total = db.search_incidents(
        from_ts=normalize_time_bound("2026-12-20"),
        to_ts=normalize_time_bound("2026-12-20", end_of_day=True),
    )
    assert day_total == 2 and {x.title for x in day} == {"i3", "i4"}, [x.title for x in day]
    db.close()
    print("PASS: DB 检索筛选/分页/排序/UTC 混存")


def test_percentile_and_summarize() -> None:
    assert percentile([], 50) is None
    assert percentile([7.0], 95) == 7.0
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([1, 2, 3, 4], 95) == 3.85

    camA_conf1 = make_incident(
        camera_id="camA", rule_id="fall", ts="2026-12-20T09:00:00+08:00",
        annotation=IncidentAnnotation(label="confirmed", reason="真"),
        evidence={"analysis_delay_s": 10.0, "vlm_queue_wait_s": 2.0, "vlm_inference_s": 8.0},
    )
    camA_conf2 = make_incident(
        camera_id="camA", rule_id="fall", ts="2026-12-20T09:10:00+08:00",
        annotation=IncidentAnnotation(label="confirmed", reason="真"),
        evidence={"analysis_delay_s": 20.0, "vlm_queue_wait_s": 4.0, "vlm_inference_s": 16.0},
    )
    camA_fp = make_incident(
        camera_id="camA", rule_id="fall", ts="2026-12-20T09:20:00+08:00",
        annotation=IncidentAnnotation(label="false_positive", reason="误报"),
        evidence={"analysis_delay_s": 30.0},
    )
    # camB 无 evidence 延迟字段：analysis_delay_s 应由 created_ts - ts 回退得到 5s
    camB_unrev = make_incident(
        camera_id="camB", rule_id="stranger", ts="2026-12-20T10:00:00+08:00",
        created_ts="2026-12-20T10:00:05+08:00", evidence={},
    )
    misses = [
        make_miss(camera_id="camA", rule_id="fall", kind="missed"),
        make_miss(camera_id="camA", rule_id="fall", kind="missed"),
        make_miss(camera_id="camB", rule_id="", kind="no_event_interval"),
    ]
    statuses = [{
        "camera_id": "camA", "camera_name": "大门", "vlm_calls": 10, "vlm_errors": 2,
        "vlm_retries": 1, "vlm_hard_failures": 0, "candidates_sent": 5,
        "reviews_done": 4, "false_positives": 1, "incidents": 3, "degraded": False,
    }]
    queue = {"enabled": True, "queued": 1, "queue_max": 4, "inflight": 0, "max_concurrency": 2}
    s = summarize(
        [camA_conf1, camA_conf2, camA_fp, camB_unrev],
        misses,
        group_by="camera",
        from_ts="2026-12-20T00:00:00+08:00",
        to_ts="2026-12-21T00:00:00+08:00",
        statuses=statuses,
        queue=queue,
    )
    t = s["totals"]
    assert t["events"] == 4 and t["confirmed"] == 2 and t["false_positive"] == 1
    assert t["unreviewed"] == 1 and t["missed"] == 2 and t["no_event_intervals"] == 1
    assert t["recall"] == 0.5, t["recall"]
    assert t["false_positive_rate"] == 0.3333, t["false_positive_rate"]
    assert t["false_positive_per_day"] == 1.0, t["false_positive_per_day"]
    assert s["range"]["days"] == 1.0
    # 延迟：分析延迟回退后共 4 个值 [5,10,20,30] → P50=15, P95=28.5
    lat = s["latency"]
    assert lat["analysis_delay_s"] == {"count": 4, "p50": 15.0, "p95": 28.5}, lat["analysis_delay_s"]
    assert lat["vlm_queue_wait_s"]["count"] == 2 and lat["vlm_queue_wait_s"]["p50"] == 3.0
    assert lat["vlm_inference_s"]["p50"] == 12.0 and lat["vlm_inference_s"]["p95"] == 15.6
    groups = {g["key"]: g for g in s["groups"]}
    assert groups["camA"]["events"] == 3 and groups["camA"]["missed"] == 2
    assert groups["camA"]["recall"] == 0.5
    assert groups["camB"]["unreviewed"] == 1 and groups["camB"]["recall"] is None
    assert groups["camB"]["no_event_intervals"] == 1
    rt = s["runtime"]
    assert rt["cameras"][0]["vlm_error_rate"] == 0.2
    assert rt["vlm_queue"]["queued"] == 1
    assert "进程启动以来" in rt["note"]

    # 按规则分层
    s_rule = summarize(
        [camA_conf1, camA_conf2, camA_fp, camB_unrev], misses,
        group_by="rule", from_ts="2026-12-20T00:00:00+08:00", to_ts="2026-12-21T00:00:00+08:00",
    )
    rg = {g["key"]: g for g in s_rule["groups"]}
    assert rg["fall"]["events"] == 3 and rg["fall"]["missed"] == 2 and rg["fall"]["recall"] == 0.5
    assert rg["stranger"]["events"] == 1 and rg["stranger"]["recall"] is None
    assert rg[""]["no_event_intervals"] == 1, rg.keys()
    print("PASS: 分位数与评估分层汇总")


def test_http_search_export_evaluation() -> None:
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app
    from camwatch.config import Settings

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-eval-"))
    settings = Settings(
        db_path=str(tmp / "e.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        auto_start=False,
        stream_buffer_s=0.0,
        mqtt_enabled=False,
    )
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        space = client.post("/api/spaces", json={"name": "客厅", "description": ""}).json()
        cam = client.post(
            "/api/cameras",
            json={"space_id": space["id"], "name": "大门", "source_type": "mediamtx",
                  "ingest_path": "cam_a", "rules": []},
        ).json()
        cam_id = cam["id"]

        def seed(title: str, ts: str, **kw: object) -> Incident:
            inc = make_incident(
                camera_id=cam_id, space_id=space["id"], title=title, ts=ts, **kw
            )
            return state.db.add_incident(inc)

        h1 = seed("h1", "2026-12-20T09:00:00+08:00", rule_id="fall", severity="critical",
                  evidence={"analysis_delay_s": 4.0, "vlm_inference_s": 2.0})
        client.patch(f"/api/incidents/{h1.id}/annotation",
                     json={"label": "confirmed", "reason": "确认", "actor": "甲"})
        h2 = seed("h2", "2026-12-20T10:00:00+08:00", rule_id="fall", severity="high")
        client.patch(f"/api/incidents/{h2.id}/annotation",
                     json={"label": "false_positive", "reason": "误报", "actor": "乙"})
        seed("h3", "2026-12-19T09:00:00+08:00", rule_id="stranger",
             incident_type="stranger", severity="high", note="旧备注")
        seed("h4", "2026-12-19T20:00:00+00:00", rule_id="water_leak",
             incident_type="water_leak", severity="critical", is_candidate=True,
             review_status="confirmed",
             evidence={"confidence": 0.8, "analysis_delay_s": 12.5,
                       "vlm_queue_wait_s": 1.5, "vlm_inference_s": 9.0, "arm_mode": "home"})
        h5 = seed("h5", "2026-12-18T09:00:00+08:00", rule_id="fall", severity="medium")
        client.patch(f"/api/incidents/{h5.id}/annotation",
                     json={"label": "ignored", "reason": "无需处理", "actor": "丙"})

        # --- D3 检索分页
        r = client.get("/api/incidents/search?page=1&page_size=2")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["total"] == 5 and body["page"] == 1 and body["page_size"] == 2
        assert [x["title"] for x in body["items"]] == ["h2", "h1"]
        page2 = client.get("/api/incidents/search?page=2&page_size=2").json()
        # UTC 串 2026-12-19T20:00Z = 本地 12-20 04:00，应排在 12-19 09:00 的 h3 之前
        assert [x["title"] for x in page2["items"]] == ["h4", "h3"], [x["title"] for x in page2["items"]]

        assert client.get("/api/incidents/search?annotation_label=confirmed").json()["total"] == 1
        assert client.get("/api/incidents/search?annotation_label=unreviewed").json()["total"] == 2
        assert client.get(f"/api/incidents/search?camera_id={cam_id}&severity=critical").json()["total"] == 2
        assert client.get("/api/incidents/search?review_status=confirmed").json()["total"] == 1
        day = client.get("/api/incidents/search?from=2026-12-20&to=2026-12-20").json()
        assert day["total"] == 3 and {x["title"] for x in day["items"]} == {"h1", "h2", "h4"}
        asc = client.get("/api/incidents/search?sort=ts_asc&page_size=1").json()
        assert asc["items"][0]["title"] == "h5"
        assert client.get("/api/incidents/search?annotation_label=bogus").status_code == 400
        assert client.get("/api/incidents/search?from=not-a-date").status_code == 400
        assert client.get("/api/incidents/search?from=2026-12-21&to=2026-12-20").status_code == 400
        assert client.get("/api/incidents/search?sort=bad").status_code == 400

        # --- D3 CSV 导出
        exp = client.get("/api/incidents/export.csv?from=2026-12-20&to=2026-12-20")
        assert exp.status_code == 200, exp.text
        assert exp.headers["content-type"].startswith("text/csv")
        assert exp.headers["x-export-total"] == "3" and exp.headers["x-export-truncated"] == "0"
        text = exp.content.decode("utf-8")
        assert text.startswith("\ufeff"), "CSV 应带 BOM"
        rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
        assert len(rows) == 3 and {r["title"] for r in rows} == {"h1", "h2", "h4"}
        h1row = next(r for r in rows if r["title"] == "h1")
        assert h1row["annotation_label"] == "confirmed" and h1row["annotation_actor"] == "甲"
        h4row = next(r for r in rows if r["title"] == "h4")
        assert h4row["arm_mode"] == "home" and h4row["review_status"] == "confirmed"
        assert "evidence" in rows[0] and "clip_path" in rows[0]

        # --- H 漏报区间 CRUD + 校验
        bad_kind = client.post("/api/evaluation/miss-reports", json={
            "camera_id": cam_id, "start_ts": "2026-12-20T11:00", "end_ts": "2026-12-20T12:00",
            "kind": "bogus",
        })
        assert bad_kind.status_code == 400
        bad_range = client.post("/api/evaluation/miss-reports", json={
            "camera_id": cam_id, "start_ts": "2026-12-20T12:00", "end_ts": "2026-12-20T11:00",
        })
        assert bad_range.status_code == 400
        assert client.post("/api/evaluation/miss-reports", json={
            "camera_id": "nope", "start_ts": "2026-12-20T11:00", "end_ts": "2026-12-20T12:00",
        }).status_code == 404
        assert client.post("/api/evaluation/miss-reports", json={
            "camera_id": cam_id, "rule_id": "nope",
            "start_ts": "2026-12-20T11:00", "end_ts": "2026-12-20T12:00",
        }).status_code == 400
        m1 = client.post("/api/evaluation/miss-reports", json={
            "camera_id": cam_id, "rule_id": "fall",
            "start_ts": "2026-12-20T11:00", "end_ts": "2026-12-20T12:00",
            "kind": "missed", "reason": "老人摔倒未告警", "created_by": "爸爸",
        })
        assert m1.status_code == 200, m1.text
        m1_body = m1.json()
        assert m1_body["id"] and m1_body["start_ts"].startswith("2026-12-20T11:00")
        m2 = client.post("/api/evaluation/miss-reports", json={
            "camera_id": cam_id, "rule_id": "stranger",
            "start_ts": "2026-12-20T13:00", "end_ts": "2026-12-20T14:00",
            "kind": "no_event_interval", "reason": "家人在家",
        }).json()
        listed = client.get(f"/api/evaluation/miss-reports?camera_id={cam_id}").json()
        assert len(listed) == 2
        # 区间重叠筛选：10:30~11:30 只与 m1 重叠
        overlap = client.get("/api/evaluation/miss-reports?from=2026-12-20T10:30&to=2026-12-20T11:30").json()
        assert [x["id"] for x in overlap] == [m1_body["id"]]

        # --- H 汇总
        day_q = "from=2026-12-20&to=2026-12-20"
        summ = client.get(f"/api/evaluation/summary?group_by=camera&{day_q}")
        assert summ.status_code == 200, summ.text
        s = summ.json()
        t = s["totals"]
        assert t["events"] == 3 and t["confirmed"] == 1 and t["false_positive"] == 1
        assert t["unreviewed"] == 1 and t["missed"] == 1 and t["no_event_intervals"] == 1
        assert t["recall"] == 0.5 and t["false_positive_rate"] == 0.5
        assert s["latency"]["analysis_delay_s"] == {"count": 2, "p50": 8.25, "p95": 12.075}
        g = s["groups"][0]
        assert g["key"] == cam_id and g["events"] == 3 and g["missed"] == 1
        assert "runtime" in s and "cameras" in s["runtime"]
        by_rule = client.get(f"/api/evaluation/summary?group_by=rule&{day_q}").json()
        keys = {g["key"] for g in by_rule["groups"]}
        assert {"fall", "water_leak", "stranger"} <= keys, keys
        assert client.get("/api/evaluation/summary?group_by=bad").status_code == 400

        # --- H 评估集导出（CSV / JSONL）
        e_csv = client.get(f"/api/evaluation/export?format=csv&{day_q}")
        assert e_csv.status_code == 200, e_csv.text
        assert e_csv.headers["x-export-total"] == "5"
        erows = list(csv.DictReader(io.StringIO(e_csv.content.decode("utf-8").lstrip("\ufeff"))))
        assert len(erows) == 5
        types = [r["record_type"] for r in erows]
        assert types.count("incident") == 3 and types.count("miss_report") == 2
        miss_row = next(r for r in erows if r["record_type"] == "miss_report" and r["reason"] == "老人摔倒未告警")
        assert miss_row["kind"] == "missed" and miss_row["rule_id"] == "fall"

        e_jsonl = client.get(f"/api/evaluation/export?format=jsonl&{day_q}")
        assert e_jsonl.status_code == 200
        lines = [json.loads(x) for x in e_jsonl.content.decode("utf-8").splitlines() if x.strip()]
        assert len(lines) == 5
        inc_lines = [x for x in lines if x["record_type"] == "incident"]
        assert len(inc_lines) == 3 and "evidence" in inc_lines[0]
        assert client.get("/api/evaluation/export?format=xml").status_code == 400

        # --- 漏报删除 + 404
        assert client.delete(f"/api/evaluation/miss-reports/{m2['id']}").status_code == 200
        assert client.delete(f"/api/evaluation/miss-reports/{m2['id']}").status_code == 404
        assert len(client.get("/api/evaluation/miss-reports").json()) == 1
    finally:
        state.shutdown()
    print("PASS: HTTP 检索/导出/漏报/评估汇总与评估集导出")


def main() -> None:
    test_db_search_filters_paging_sort()
    test_percentile_and_summarize()
    test_http_search_export_evaluation()
    print("ALL PASS: 第 2 波 D3 检索导出 + H 评估集")


if __name__ == "__main__":
    main()
