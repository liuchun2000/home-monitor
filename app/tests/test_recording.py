"""第 3 波自测：D1 事件触发录像 + 保留策略 + D2 回放 API/Range + 管道触发绑定。

运行：
    cd app && .venv/bin/python tests/test_recording.py

不依赖真实 ffmpeg：用 FakeEncoder 注入 RecordingManager，验证录制生命周期与落盘/回填；
管道触发用 FakeRecorder 验证门控通过即 start、事件落库即 bind。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402
from camwatch.models import (  # noqa: E402
    Camera,
    CameraRule,
    EventRule,
    Incident,
    PipelineState,
    Space,
    TriggerMode,
)
from camwatch.pipeline.ring import FrameItem  # noqa: E402
from camwatch.recording import RecordingManager, resolve_clip_path  # noqa: E402


class FakeEncoder:
    instances: list["FakeEncoder"] = []

    def __init__(self, path: Path, width: int, height: int, fps: int) -> None:
        self.path = Path(path)
        self.width = width
        self.height = height
        self.fps = fps
        self.writes = 0
        self.closed = False
        FakeEncoder.instances.append(self)

    def write(self, frame: object) -> None:
        self.writes += 1

    def close(self) -> None:
        self.closed = True
        self.path.write_bytes(b"FAKE-MP4" + bytes(range(16)))


def make_frame(h: int = 36, w: int = 64):
    import numpy as np

    return np.zeros((h, w, 3), dtype=np.uint8)


def make_incident(camera_id: str = "cam1", **kw: object) -> Incident:
    base: dict[str, object] = dict(
        camera_id=camera_id, rule_id="fall", incident_type="fall",
        severity="high", title="测试事件", ts="2026-12-20T20:00:00+08:00",
    )
    base.update(kw)
    return Incident(**base)  # type: ignore[arg-type]


def make_settings(tmp: Path, **kw: object) -> Settings:
    data: dict[str, object] = dict(
        db_path=str(tmp / "r.db"),
        evidence_dir=str(tmp / "evidence"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        clips_enabled=True,
        clip_pre_s=0.1,
        clip_post_s=0.2,
        clip_tail_s=0.05,
        clip_max_s=0.8,
        clip_fps=10,
        clip_width=64,
        clips_retention_days=7,
        clips_max_bytes=1024 * 1024,
        auto_start=False,
        stream_buffer_s=0.0,
    )
    data.update(kw)
    return Settings(**data)  # type: ignore[arg-type]


def test_recording_flow_and_db_binding() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-rec-"))
    settings = make_settings(tmp)
    db = Database(settings.db_path)
    inc = db.add_incident(make_incident())
    FakeEncoder.instances = []
    manager = RecordingManager(
        settings, db,
        encoder_factory=lambda p, w, h, fps: FakeEncoder(p, w, h, fps),
    )
    try:
        now = time.monotonic()
        pre = [
            FrameItem(now - 0.4, make_frame(), [], "main"),
            FrameItem(now - 0.2, make_frame(), [], "main"),
            FrameItem(now - 0.1, make_frame(), [], "prefetch"),
        ]
        latest = make_frame()
        handle = manager.start(
            "cam1", "fall", pre, lambda: latest, trigger_ts=now,
        )
        assert handle is not None, "应成功启动录制"
        manager.bind(handle, inc.id)
        handle.thread.join(timeout=4.0)
        assert handle.finished, f"录制线程应在超时前结束: {handle.error}"
        assert not handle.error, handle.error
        assert handle.finalized, "绑定事件后应完成改名/回填"
        assert handle.clip_path == f"cam1/{inc.id}.mp4", handle.clip_path

        dest = resolve_clip_path(settings.clips_dir, handle.clip_path)
        assert dest is not None and dest.exists(), "片段文件应改名落盘到 incident_id.mp4"
        assert not handle.tmp_path.exists(), "临时文件应已移除"
        assert dest.read_bytes().startswith(b"FAKE-MP4")

        item = db.get_incident(inc.id)
        assert item is not None
        assert item.clip_path == f"cam1/{inc.id}.mp4", item.clip_path
        assert item.clip_meta.get("bound") is True
        assert item.clip_meta.get("codec") == "h264"
        assert item.clip_meta.get("fps") == 10
        assert item.clip_meta.get("frames", 0) > 0, item.clip_meta
        assert item.clip_meta.get("size_bytes", 0) > 0
        assert item.clip_meta.get("pre_s") == 0.1 and item.clip_meta.get("post_s") == 0.2
        assert FakeEncoder.instances and FakeEncoder.instances[0].closed
        print("PASS: 录像生命周期 + 改名落盘 + 回填 clip_path/clip_meta")
    finally:
        manager.close()
        db.close()


def test_busy_camera_skips_second_recording() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-rec-busy-"))
    settings = make_settings(tmp, clip_post_s=0.3, clip_max_s=0.5)
    db = Database(settings.db_path)
    manager = RecordingManager(
        settings, db, encoder_factory=lambda p, w, h, fps: FakeEncoder(p, w, h, fps)
    )
    try:
        now = time.monotonic()
        f = make_frame()
        h1 = manager.start("cam1", "fall", [FrameItem(now, f, [], "main")], lambda: f, trigger_ts=now)
        assert h1 is not None
        h2 = manager.start("cam1", "fall", [FrameItem(now, f, [], "main")], lambda: f, trigger_ts=now)
        assert h2 is None, "同一摄像头已有录制进行中时应跳过重复录制"
        assert manager.stats()["skipped_busy"] == 1
        h1.thread.join(timeout=3.0)
        assert h1.finished
    finally:
        manager.close()
        db.close()
    print("PASS: 同摄像头并发触发跳过")


def test_http_clip_range_and_delete() -> None:
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-clip-http-"))
    settings = make_settings(tmp, clips_enabled=False)
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        space = client.post("/api/spaces", json={"name": "客厅"}).json()
        cam = client.post(
            "/api/cameras",
            json={"space_id": space["id"], "name": "大门", "source_type": "mediamtx",
                  "ingest_path": "cam_a", "rules": []},
        ).json()
        cam_id = cam["id"]
        inc = state.db.add_incident(make_incident(camera_id=cam_id))
        no_clip = state.db.add_incident(make_incident(camera_id=cam_id, title="无片段"))

        # 无片段 → 404
        assert client.get(f"/api/incidents/{no_clip.id}/clip").status_code == 404

        folder = Path(settings.clips_dir) / cam_id
        folder.mkdir(parents=True, exist_ok=True)
        clip_file = folder / f"{inc.id}.mp4"
        clip_file.write_bytes(b"0123456789")
        state.db.update_incident_clip(inc.id, f"{cam_id}/{inc.id}.mp4", {"fps": 10})

        r = client.get(f"/api/incidents/{inc.id}/clip")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("video/mp4")
        assert r.headers.get("accept-ranges") == "bytes"
        assert r.content == b"0123456789"

        r2 = client.get(f"/api/incidents/{inc.id}/clip", headers={"Range": "bytes=2-5"})
        assert r2.status_code == 206, r2.text
        assert r2.content == b"2345"
        assert r2.headers["content-range"] == "bytes 2-5/10"

        r3 = client.get(f"/api/incidents/{inc.id}/clip", headers={"Range": "bytes=-3"})
        assert r3.status_code == 206 and r3.content == b"789"

        r4 = client.get(f"/api/incidents/{inc.id}/clip", headers={"Range": "bytes=99-"})
        assert r4.status_code == 416, r4.text
        assert r4.headers.get("content-range") == "bytes */10"

        r5 = client.get(f"/api/incidents/{inc.id}/clip", headers={"Range": "bogus"})
        assert r5.status_code == 416

        # 删除事件同步删片段
        d = client.delete(f"/api/incidents/{inc.id}")
        assert d.status_code == 200 and d.json()["ok"] is True
        assert not clip_file.exists(), "删除事件应同步清理录像片段"

        # clip_path 为空/丢失时，仍按 <camera_id>/<incident_id>.mp4 约定兜底清理
        orphan_file = folder / f"{no_clip.id}.mp4"
        orphan_file.write_bytes(b"orphan-clip")
        d2 = client.delete(f"/api/incidents/{no_clip.id}")
        assert d2.status_code == 200 and d2.json()["ok"] is True
        assert not orphan_file.exists(), "clip_path 为空时也应按约定清理片段"
        print("PASS: HTTP 片段回放/Range/404/删除清理")
    finally:
        state.shutdown()
        set_state(None)


def test_retention_days_and_max_bytes() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-clean-"))
    settings = make_settings(tmp, clips_retention_days=7, clips_max_bytes=1000)
    db = Database(settings.db_path)
    clips = Path(settings.clips_dir) / "cam1"
    clips.mkdir(parents=True, exist_ok=True)
    now = 2_000_000_000.0
    inc_old = db.add_incident(make_incident())
    inc_mid = db.add_incident(make_incident(title="mid"))
    inc_new = db.add_incident(make_incident(title="new"))
    # 10 天前（超期）、2 天前、1 天前；后两个各 600B，总量 1200B > 1000B
    files = []
    for inc, age_days, size in [(inc_old, 10, 400), (inc_mid, 2, 600), (inc_new, 1, 600)]:
        p = clips / f"{inc.id}.mp4"
        p.write_bytes(b"x" * size)
        mtime = now - age_days * 86400
        os.utime(p, (mtime, mtime))
        db.update_incident_clip(inc.id, f"cam1/{inc.id}.mp4", {"size_bytes": size})
        files.append(p)
    manager = RecordingManager(settings, db)
    try:
        res = manager.cleanup(now=now)
        assert res["deleted"] == 2, res
        assert not files[0].exists(), "超过保留天数的应删除"
        assert not files[1].exists(), "总量超配额时应最旧优先删除"
        assert files[2].exists(), "最新片段应保留"
        assert db.get_incident(inc_old.id).clip_path == ""
        assert db.get_incident(inc_old.id).clip_meta.get("cleaned") is True
        assert db.get_incident(inc_mid.id).clip_path == ""
        assert db.get_incident(inc_new.id).clip_path == f"cam1/{inc_new.id}.mp4"
        st = manager.storage_status()
        assert st["clip_files"] == 1 and st["clips_bytes"] == 600, st
        assert st["limit_bytes"] == 1000 and st["ratio"] > 0
        # 路径穿越防护
        assert resolve_clip_path(settings.clips_dir, "../../etc/passwd") is None
        print("PASS: 保留天数 + 总量配额清理 + 回写事件 + 路径防护")
    finally:
        manager.close()
        db.close()


class FakeRecorder:
    def __init__(self) -> None:
        self.starts: list[dict[str, object]] = []
        self.binds: list[tuple[object, str]] = []
        self.cancelled: list[str] = []

    def start(self, camera_id, rule_id, pre_frames, latest_frame, *, trigger_ts=None):
        handle = {"camera_id": camera_id, "rule_id": rule_id,
                  "pre_frames": len(pre_frames), "trigger_ts": trigger_ts}
        self.starts.append(handle)
        return handle

    def bind(self, handle, incident_id):
        self.binds.append((handle, incident_id))

    def cancel_camera(self, camera_id):
        self.cancelled.append(camera_id)


def test_sampler_triggers_and_binds_recording() -> None:
    from camwatch.pipeline.sampler import CameraWorker
    from camwatch.streaming.synthetic import SyntheticStream
    from camwatch.vision.detector import StubDetector
    from camwatch.vision.vlm import StubVlm

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-rec-pipe-"))
    settings = make_settings(tmp, clip_pre_s=5.0)
    db = Database(settings.db_path)
    space = Space(name="测试空间")
    db.save_space(space)
    rule = EventRule(
        id="fall", name="摔倒", trigger_mode=TriggerMode.OBJECT,
        trigger_classes=["person"], object_min_confidence=0.4,
        idle_interval_s=0.05, active_interval_s=0.01, pre_buffer_s=0.05,
        window_s=0.08, vlm_max_frames=2, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    cam = Camera(name="bedroom", space_id=space.id, rules=[CameraRule(rule_id="fall")])
    recorder = FakeRecorder()
    detector = StubDetector([[], [], ["person"]])
    vlm = StubVlm([{"is_event": True, "confidence": 0.93, "reason": "自测命中"}])
    w = CameraWorker(
        cam, [rule], settings, db, detector, vlm,
        stream_factory=lambda: SyntheticStream(fps=60),
        recorder=recorder,
    )
    try:
        w.start()
        deadline = time.time() + 6
        while time.time() < deadline and not recorder.binds:
            time.sleep(0.02)
        w.stop()
        st = w.get_status()
        assert recorder.starts, "门控通过应启动事件录像"
        assert recorder.binds, (
            f"事件落库应绑定录像到 incident id; starts={recorder.starts}, "
            f"incidents={[(i.incident_type, i.title) for i in db.list_incidents()]}, "
            f"status={st.model_dump()}"
        )
        assert recorder.starts[0]["camera_id"] == cam.id
        assert recorder.starts[0]["rule_id"] == "fall"
        assert recorder.starts[0]["pre_frames"] >= 1, "触发前应带上主环帧"
        handle, incident_id = recorder.binds[0]
        item = db.get_incident(incident_id)
        assert item is not None and item.rule_id == "fall"
        assert cam.id in recorder.cancelled, "worker 停止应通知取消该摄像头录制"
        assert db.get_incident(incident_id).id == incident_id
        print("PASS: 管道门控触发录像 + _emit 绑定 + 停止取消")
    finally:
        db.close()


def test_custom_encoder_does_not_require_ffmpeg() -> None:
    """CI/精简环境没有系统 ffmpeg 时，注入自定义 encoder 的录制仍应正常工作。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-rec-noffmpeg-"))
    settings = make_settings(tmp, clip_post_s=0.1, clip_max_s=0.5)
    db = Database(settings.db_path)
    manager = RecordingManager(
        settings, db, encoder_factory=lambda p, w, h, fps: FakeEncoder(p, w, h, fps)
    )
    # 模拟环境无 ffmpeg：只有默认编码器才该因此禁用录像
    manager._ffmpeg_available = lambda: False  # type: ignore[method-assign]
    try:
        now = time.monotonic()
        f = make_frame()
        handle = manager.start("cam1", "fall", [FrameItem(now, f, [], "main")], lambda: f, trigger_ts=now)
        assert handle is not None, "注入自定义编码器时不应依赖系统 ffmpeg"
        handle.thread.join(timeout=3.0)
        assert handle.finished and not handle.error, handle.error
    finally:
        manager.close()
        db.close()


def main() -> None:
    test_recording_flow_and_db_binding()
    test_busy_camera_skips_second_recording()
    test_custom_encoder_does_not_require_ffmpeg()
    test_http_clip_range_and_delete()
    test_retention_days_and_max_bytes()
    test_sampler_triggers_and_binds_recording()
    print("ALL PASS: D1/D2 事件录像与回放")


if __name__ == "__main__":
    main()
