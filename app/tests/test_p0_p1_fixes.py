"""本轮 P0/P1 修复回归：通知策略/摘要、录像触发点与归属、删除级联、数据层迁移。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402
from camwatch.evaluation import EvaluationAccumulator  # noqa: E402
from camwatch.models import (  # noqa: E402
    Camera, CameraRule, EventRule, Incident, MissReport, NotificationPolicy,
    QuietWindow, ReviewStatus, Space, TriggerMode,
)
from camwatch.notify import PolicyNotifier  # noqa: E402
from camwatch.pipeline.ring import FrameItem  # noqa: E402
from camwatch.vision.vlm import VlmVerdict  # noqa: E402


class RecordingNotifier:
    def __init__(self) -> None:
        self.published: list[Incident] = []

    def publish(self, incident: Incident) -> bool:
        self.published.append(incident)
        return True

    def close(self) -> None:
        pass


def fixed_now(y: int, m: int, d: int, hh: int, mm: int):
    tz = ZoneInfo("Asia/Shanghai")
    return lambda: datetime(y, m, d, hh, mm, tzinfo=tz)


def make_incident(**kw: object) -> Incident:
    base = dict(camera_id="cam1", rule_id="fall", incident_type="fall",
                severity="warning", title="测试事件")
    base.update(kw)  # type: ignore[arg-type]
    return Incident(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- QuietWindow
def test_cross_midnight_with_days() -> None:
    """周一 22:00-07:00 窗口：周二 02:00 仍属于周一夜，应命中；周一 23:00 命中。"""
    pol = NotificationPolicy(quiet_windows=[
        QuietWindow(start="22:00", end="07:00", days=[0])
    ])
    # 2026-12-21 周一
    for dt, expected in [
        ((2026, 12, 21, 23, 0), True),   # 周一晚：窗口开始日
        ((2026, 12, 22, 2, 0), True),    # 周二凌晨：仍在周一夜窗口内
        ((2026, 12, 22, 23, 0), False),  # 周二晚：days 不含周二
        ((2026, 12, 23, 2, 0), False),   # 周三凌晨：周二夜不命中
        ((2026, 12, 21, 6, 0), False),   # 周一凌晨：属于周日夜，不命中
    ]:
        pn = PolicyNotifier(RecordingNotifier(), lambda cid: pol, now_fn=fixed_now(*dt))
        ok = pn.publish(make_incident())
        assert ok is (not expected), f"{dt} 命中期望={expected}"


# ---------------------------------------------------------------- summary_notify
def test_summary_notify_sends_digest_at_window_end() -> None:
    inner = RecordingNotifier()
    pol = NotificationPolicy(
        dedup_window_s=10.0, dedup_scope="rule", summary_notify=True
    )
    clock = {"t": 0.0}
    pn = PolicyNotifier(inner, lambda cid: pol,
                        now_fn=fixed_now(2026, 12, 21, 14, 0),
                        mono_fn=lambda: clock["t"])
    i1, i2, i3 = make_incident(), make_incident(), make_incident()
    assert pn.publish(i1) is True
    assert pn.publish(i2) is False
    assert pn.publish(i3) is False
    assert len(inner.published) == 1
    clock["t"] = 10.5
    assert pn.flush_due() == 1, "窗口结束应补发一条摘要"
    assert len(inner.published) == 2
    summary = inner.published[1]
    assert summary.incident_type == "notify_summary"
    assert summary.severity == "info"
    meta = summary.evidence["notify_summary"]
    assert meta["count"] == 3
    assert meta["first_incident_id"] == i1.id
    assert meta["last_incident_id"] == i3.id
    assert summary.title.startswith("[聚合摘要]")
    # 窗口已结算，再 flush 不重复发
    assert pn.flush_due() == 0


def test_summary_notify_single_event_no_digest() -> None:
    inner = RecordingNotifier()
    pol = NotificationPolicy(dedup_window_s=10.0, summary_notify=True)
    clock = {"t": 0.0}
    pn = PolicyNotifier(inner, lambda cid: pol,
                        now_fn=fixed_now(2026, 12, 21, 14, 0),
                        mono_fn=lambda: clock["t"])
    assert pn.publish(make_incident()) is True
    clock["t"] = 20.0
    assert pn.flush_due() == 0
    assert len(inner.published) == 1


def test_summary_notify_disabled_no_digest() -> None:
    inner = RecordingNotifier()
    pol = NotificationPolicy(dedup_window_s=10.0, summary_notify=False)
    clock = {"t": 0.0}
    pn = PolicyNotifier(inner, lambda cid: pol,
                        now_fn=fixed_now(2026, 12, 21, 14, 0),
                        mono_fn=lambda: clock["t"])
    pn.publish(make_incident())
    pn.publish(make_incident())
    clock["t"] = 20.0
    assert pn.flush_due() == 0
    assert len(inner.published) == 1


# ---------------------------------------------------------------- recording trigger
class FakeRecorder:
    def __init__(self) -> None:
        self.starts: list[dict] = []
        self.binds: list[tuple[object, str]] = []
        self.cancelled: list[object] = []

    def start(self, camera_id, rule_id, pre_frames, latest_frame, *, trigger_ts=None):
        handle = {"camera_id": camera_id, "rule_id": rule_id,
                  "trigger_ts": trigger_ts, "incident_id": ""}
        self.starts.append(handle)
        return handle

    def bind(self, handle, incident_id):
        handle["incident_id"] = incident_id
        self.binds.append((handle, incident_id))

    def cancel(self, handle):
        self.cancelled.append(handle)

    def cancel_camera(self, camera_id):
        pass


def make_worker(tmp: Path, rule: EventRule):
    from camwatch.pipeline.sampler import CameraWorker
    from camwatch.streaming.synthetic import SyntheticStream
    from camwatch.vision.vlm import StubVlm

    settings = Settings(
        db_path=str(tmp / "w.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        auto_start=False, stream_buffer_s=0.0, clip_pre_s=0.1,
    )
    db = Database(settings.db_path)
    space = Space(name="测试空间")
    db.save_space(space)
    cam = Camera(name="测试相机", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    recorder = FakeRecorder()
    w = CameraWorker(
        cam, [rule], settings, db, None, StubVlm([]),
        stream_factory=lambda: SyntheticStream(fps=60), recorder=recorder,
    )
    return w, db, recorder, cam


def _rt(rule: EventRule):
    from camwatch.pipeline._worker_common import RuleRuntime

    rt = RuleRuntime(rule)
    rt.trigger_ts = time.monotonic()
    rt.window = [FrameItem(rt.trigger_ts, np.zeros((36, 64, 3), dtype=np.uint8), [])]
    return rt


def test_schedule_rule_no_recording_until_hit() -> None:
    """schedule 规则未命中不启动录像；命中发事件时才补录并绑定。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-sched-"))
    rule = EventRule(
        id="window_open", name="窗户", trigger_mode=TriggerMode.SCHEDULE,
        idle_interval_s=120.0, window_s=0.0, vlm_max_frames=1,
        cooldown_s=0.0, save_evidence=False,
    )
    w, db, recorder, _cam = make_worker(tmp, rule)
    try:
        rt = _rt(rule)
        w._handle_verdict(rt, VlmVerdict(is_event=False, confidence=0.1, reason="no", raw={}))
        assert recorder.starts == [], "schedule 未命中不应启动录像"
        assert db.list_incidents() == []
        w._handle_verdict(rt, VlmVerdict(is_event=True, confidence=0.9, reason="open", raw={}))
        assert len(recorder.starts) == 1, "命中发事件时才启动录像"
        assert len(recorder.binds) == 1
        handle, incident_id = recorder.binds[0]
        assert handle is recorder.starts[0]
        item = db.get_incident(incident_id)
        assert item is not None and item.incident_type == "window_open"
    finally:
        w.stop()
        db.close()


def test_coarse_candidate_clip_belongs_to_formal_event() -> None:
    """candidate_first + candidate_notify=false：粗判不绑定片段，正式告警事件绑定。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-cand-"))
    rule = EventRule(
        id="fall", name="摔倒", trigger_mode=TriggerMode.OBJECT,
        trigger_classes=["person"], object_min_confidence=0.4,
        candidate_first=True, candidate_notify=False,
        idle_interval_s=5.0, active_interval_s=0.25, window_s=1.0,
        cooldown_s=0.0, save_evidence=False,
    )
    w, db, recorder, _cam = make_worker(tmp, rule)
    try:
        rt = _rt(rule)
        w._start_recording(rt, rt.trigger_ts)
        cand = w._emit(
            rt, VlmVerdict(is_event=True, confidence=0.0, reason="gate", raw={}),
            "fall_candidate", rule.severity, "[粗判] 候选",
            review_status=ReviewStatus.COARSE_ONLY.value, notify=False,
        )
        assert len(recorder.starts) == 1
        assert recorder.binds == [], "粗判不告警，不应绑定片段"
        assert rt.recording is not None and rt.recording_bound is False
        rt.candidate_incident_id = cand.id
        rt.candidate_is_cached = True
        assert w._reconcile_candidate(
            rt, VlmVerdict(is_event=True, confidence=0.92, reason="确认摔倒", raw={})
        ) is True
        assert len(recorder.binds) == 1
        handle, formal_id = recorder.binds[0]
        assert formal_id != cand.id
        assert handle is recorder.starts[0]
        formal = db.get_incident(formal_id)
        assert formal is not None and formal.incident_type == "fall"
        assert db.get_incident(cand.id).review_status == ReviewStatus.CONFIRMED.value
    finally:
        w.stop()
        db.close()


def test_coarse_candidate_miss_cancels_recording() -> None:
    """粗判候选 VLM 未命中：取消未绑定录像，不留下无主文件继续编码。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-miss-"))
    rule = EventRule(
        id="fall", name="摔倒", trigger_mode=TriggerMode.OBJECT,
        trigger_classes=["person"], candidate_first=True, candidate_notify=False,
        cooldown_s=0.0, save_evidence=False,
    )
    w, db, recorder, _cam = make_worker(tmp, rule)
    try:
        rt = _rt(rule)
        w._start_recording(rt, rt.trigger_ts)
        cand = w._emit(
            rt, VlmVerdict(is_event=True, confidence=0.0, reason="gate", raw={}),
            "fall_candidate", rule.severity, "[粗判] 候选",
            review_status=ReviewStatus.COARSE_ONLY.value, notify=False,
        )
        rt.candidate_incident_id = cand.id
        rt.candidate_is_cached = True
        w._finish_vlm(rt, VlmVerdict(is_event=False, confidence=0.1, reason="误报", raw={}))
        assert recorder.binds == []
        assert len(recorder.cancelled) == 1
        assert rt.recording is None
        assert db.get_incident(cand.id).review_status == ReviewStatus.FALSE_POSITIVE.value
    finally:
        w.stop()
        db.close()


def test_recording_cancel_removes_tmp_file() -> None:
    """RecordingManager.cancel 对未绑定句柄应及时删临时文件并计数。"""
    from camwatch.recording import RecordingManager

    class FakeEncoder:
        def __init__(self, path: Path, width: int, height: int, fps: int) -> None:
            self.path = path

        def write(self, frame: object) -> None:
            pass

        def close(self) -> None:
            self.path.write_bytes(b"FAKE")

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-cancel-"))
    settings = Settings(
        db_path=str(tmp / "r.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=True, clip_pre_s=0.1, clip_post_s=5.0, clip_tail_s=0.1,
        clip_max_s=10.0, clip_fps=10, clip_width=64, auto_start=False,
        stream_buffer_s=0.0,
    )
    db = Database(settings.db_path)
    mgr = RecordingManager(settings, db, encoder_factory=FakeEncoder)
    try:
        now = time.monotonic()
        frame = np.zeros((36, 64, 3), dtype=np.uint8)
        handle = mgr.start("cam1", "fall", [FrameItem(now, frame, [], "main")],
                           lambda: frame, trigger_ts=now)
        assert handle is not None
        time.sleep(0.15)
        mgr.cancel(handle)
        handle.thread.join(timeout=3.0)
        assert handle.finished and handle.finalized
        assert not handle.tmp_path.exists(), "取消后临时文件应被删除"
        assert mgr.stats().get("cancelled") == 1
    finally:
        mgr.close()
        db.close()


# ---------------------------------------------------------------- delete cascade
def test_delete_camera_cascade_and_space_guard() -> None:
    os.environ["CAMWATCH_STUB"] = "1"
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-del-"))
    settings = Settings(
        db_path=str(tmp / "d.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        auto_start=False, stream_buffer_s=0.0, mqtt_enabled=False,
    )
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        space = client.post("/api/spaces", json={"name": "客厅"}).json()
        cam = client.post("/api/cameras", json={
            "space_id": space["id"], "name": "大门", "source_type": "direct",
            "pull_url": "rtsp://x/1", "enabled": False, "rules": [],
        }).json()
        cid = cam["id"]
        # 关联摄像头时禁止删除空间
        assert client.delete(f"/api/spaces/{space['id']}").status_code == 400

        inc = state.db.add_incident(Incident(
            camera_id=cid, space_id=space["id"], rule_id="fall",
            incident_type="fall", severity="high", title="待删事件",
        ))
        state.db.update_incident_annotation(inc.id, "confirmed", "测试", "tester")
        state.db.add_miss_report(MissReport(
            camera_id=cid, rule_id="fall",
            start_ts="2026-12-21T00:00:00+08:00", end_ts="2026-12-21T01:00:00+08:00",
        ))
        ev_dir = Path(settings.evidence_dir) / cid
        ev_dir.mkdir(parents=True, exist_ok=True)
        frame = ev_dir / "x.jpg"
        frame.write_bytes(b"JPG")
        state.db.update_incident_evidence(inc.id, str(frame), {"strategy": "test"})

        clips_dir = Path(settings.clips_dir) / cid
        clips_dir.mkdir(parents=True, exist_ok=True)
        clip = clips_dir / f"{inc.id}.mp4"
        clip.write_bytes(b"MP4")
        orphan = clips_dir / "capture_orphan.mp4"
        orphan.write_bytes(b"X")
        state.db.update_incident_clip(inc.id, f"{cid}/{inc.id}.mp4", {"fps": 10})

        assert client.delete(f"/api/cameras/{cid}").status_code == 200
        assert state.db.get_incident(inc.id) is None, "事件应被级联删除"
        assert state.db.list_miss_reports() == [], "漏报报告应被级联删除"
        assert state.db.list_incident_annotations(inc.id) == [], "标注应被级联删除"
        assert not frame.exists(), "证据图应被删除"
        assert not clip.exists() and not orphan.exists(), "片段与临时文件应被删除"
        assert not clips_dir.exists() and not ev_dir.exists(), "摄像头目录应被删除"
        # 摄像头删除后空间可删
        assert client.delete(f"/api/spaces/{space['id']}").status_code == 200
    finally:
        state.shutdown()
        set_state(None)


# ---------------------------------------------------------------- data layer migration
def test_v1_database_migrates_to_numeric_epoch_indexes() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-fix-mig-"))
    path = tmp / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE incidents (
            id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, rule_id TEXT NOT NULL,
            incident_type TEXT NOT NULL, severity TEXT, ts TEXT, data TEXT NOT NULL
        );
        CREATE INDEX idx_incidents_ts ON incidents(ts);
        CREATE INDEX idx_incidents_camera ON incidents(camera_id);
        CREATE TABLE miss_reports (
            id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, rule_id TEXT DEFAULT '',
            start_ts TEXT NOT NULL, end_ts TEXT NOT NULL, kind TEXT NOT NULL,
            reason TEXT DEFAULT '', created_by TEXT DEFAULT '', created_ts TEXT
        );
        CREATE INDEX idx_miss_reports_time ON miss_reports(start_ts);
        """
    )
    inc = Incident(
        camera_id="cam1", space_id="sp1", rule_id="fall",
        incident_type="fall", severity="high", title="旧事件",
        ts="2026-12-21T10:00:00+08:00",
    )
    conn.execute(
        "INSERT INTO incidents(id,camera_id,rule_id,incident_type,severity,ts,data) "
        "VALUES (?,?,?,?,?,?,?)",
        (inc.id, inc.camera_id, inc.rule_id, inc.incident_type, inc.severity,
         inc.ts, json.dumps(inc.model_dump(mode="json"), ensure_ascii=False)),
    )
    conn.execute(
        "INSERT INTO miss_reports(id,camera_id,rule_id,start_ts,end_ts,kind,reason,created_by,created_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("mr1", "cam1", "fall", "2026-12-21T09:00:00+08:00",
         "2026-12-21T11:00:00+08:00", "missed", "", "", "2026-12-21T11:05:00+08:00"),
    )
    conn.commit()
    conn.close()

    db = Database(str(path))
    try:
        version = db._conn.execute("PRAGMA user_version").fetchone()[0]
        assert int(version) == 5  # v2 数值索引 + v3 users/sessions + v4 pets + v5 watch_zones/zone_bindings/zone_states
        names = {r["name"] for r in db._conn.execute("PRAGMA table_info(incidents)").fetchall()}
        assert {"ts_epoch", "space_id", "annotation_label", "review_status", "is_candidate"} <= names
        cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(miss_reports)").fetchall()}
        assert {"start_epoch", "end_epoch"} <= cols
        # 旧库索引已替换为 epoch 索引
        indexes = {r["name"] for r in db._conn.execute("PRAGMA index_list(incidents)").fetchall()}
        assert "idx_incidents_ts_epoch" in indexes and "idx_incidents_ts" not in indexes

        loaded = db.list_incidents(camera_id="cam1")
        assert len(loaded) == 1 and loaded[0].id == inc.id
        found, total = db.search_incidents(space_id="sp1", annotation_label="unreviewed")
        assert total == 1 and found[0].id == inc.id, "空间/标注筛选应使用迁移后的派生列"
        assert [i.id for i in db.iter_incidents()] == [inc.id]
        reports = db.list_miss_reports(
            from_ts="2026-12-21T10:30:00+08:00", to_ts="2026-12-21T12:00:00+08:00"
        )
        assert [r.id for r in reports] == ["mr1"], "漏报重叠检索应走 epoch 列"

        acc = EvaluationAccumulator(from_ts="2026-12-21T00:00:00+08:00",
                                    to_ts="2026-12-22T00:00:00+08:00")
        for item in db.iter_incidents():
            acc.add_incident(item)
        summary = acc.result()
        assert summary["totals"]["events"] == 1
    finally:
        db.close()
