"""拉流健康判定与自动重连自测（解码劣化修复）。

运行：
    cd app && .venv/bin/python tests/test_stream_health.py

背景：RTSP 长连接跑几分钟后解码器会累积错误，典型现象是
  [h264] error while decoding MB 18 20
  [h264] corrupted macroblock ...
但 OpenCV 这一层**不抛异常**——要么返回一张整幅灰块图，要么卡住反复吐同一帧。
旧实现只在 grab/retrieve 抛异常时重连，于是坏连接被一直沿用。

这里用假 VideoCapture 逐条验证四类信号：
  S1 连续 grab 失败           -> 立刻重连（不等 reconnect_interval_s）
  S2 连续两帧灰块             -> 重连（单帧放过）
  S3 画面完全不变超过阈值     -> 重连
  S4 连接寿命到期             -> 巡检期主动重建
以及：坏帧不交给上层（返回 None）、重建后首读多丢旧帧、健康计数可观测。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                            # noqa: E402
from camwatch.pipeline.ring import FrameRing                       # noqa: E402
from camwatch.streaming.shared import SharedFrameSource             # noqa: E402
from camwatch.streaming.source import VideoStream                  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream           # noqa: E402

passed: list[str] = []

GRAY = np.full((72, 128, 3), 128, dtype=np.uint8)                # 解码失败的典型填充帧
NOISE = np.random.default_rng(7).integers(0, 255, (72, 128, 3), dtype=np.uint8)
BLACK = np.zeros((72, 128, 3), dtype=np.uint8)                   # 正常黑场，不该被判坏帧


class FakeCap:
    """可控的假 VideoCapture：按脚本返回 grab/retrieve 结果。

    plan 用**同一个列表对象**在多次"重连"之间共享，便于模拟"重连后依然读不到帧"。
    """

    def __init__(self, plan: list) -> None:
        self.plan = plan          # 故意不做拷贝：重连后的新 cap 接着消费同一份脚本
        self.released = False
        self.grabs = 0

    def grab(self) -> bool:
        self.grabs += 1
        if self.plan:
            step = self.plan.pop(0)
            if step == "fail":
                return False
        return True

    def retrieve(self):
        frame = FRAME_OVERRIDE.pop(0) if FRAME_OVERRIDE else NOISE.copy()
        return True, frame

    def read(self):
        """drain_frames=0 时走 read() 而不是 grab+retrieve。"""
        return True, (FRAME_OVERRIDE.pop(0) if FRAME_OVERRIDE else NOISE.copy())

    def release(self) -> None:
        self.released = True


FRAME_OVERRIDE: list = []


def attach(stream: VideoStream, plan: list) -> FakeCap:
    """把假 cap 挂到 VideoStream 上，模拟"已经连上"的状态，不真的去连 RTSP。"""
    cap = FakeCap(plan)
    stream._cap = cap
    stream._opened = True
    stream._opened_at = time.monotonic()
    stream._reads_since_open = 0
    return cap


def patch_open(stream: VideoStream, plan: list) -> list:
    """open() 换成"重新挂一个假 cap"，否则重连会真的去连 RTSP。返回重开次数列表。"""
    opened: list[int] = []

    def _open() -> bool:
        attach(stream, plan)
        opened.append(1)
        return True

    stream.open = _open   # type: ignore[method-assign]
    return opened


def make_stream(**kw) -> VideoStream:
    base = dict(drain_frames=0, reconnect_interval_s=0.0, open_timeout_s=0.1,
                frozen_timeout_s=0.0, max_age_s=0.0)
    base.update(kw)
    return VideoStream("rtsp://127.0.0.1:1/fake", **base)


# --------------------------------------------------------------------------- S1
def test_s1_consecutive_grab_failures_reconnect() -> None:
    plan = ["fail"] * 6
    stream = make_stream(max_consecutive_failures=3, failure_burst=99)
    patch_open(stream, plan)
    attach(stream, plan)

    results = [stream.read() for _ in range(3)]
    assert results == [None, None, None], results
    # 前两次只关连接，第三次达到阈值 -> 记一次重连并允许立刻重开
    assert stream._reconnects == 1, stream.health
    assert "grab 失败" in stream.health["reconnect_reason"], stream.health
    assert stream._last_attempt == 0.0, "重连后应允许下一次 read 立即重开，而不是干等 2s"
    assert stream.health["consecutive_failures"] == 0, "重连后失败计数要清零"
    passed.append("S1 连续 grab 失败 -> 立刻重连")


# --------------------------------------------------------------------------- S2
def test_s2_garbage_frames_reconnect() -> None:
    global FRAME_OVERRIDE
    stream = make_stream(max_consecutive_failures=99, failure_burst=99)
    patch_open(stream, [])
    attach(stream, [])
    FRAME_OVERRIDE = [GRAY.copy(), GRAY.copy()]
    try:
        first = stream.read()
        assert first is None, "灰块帧不该交给 YOLO"
        assert stream._reconnects == 0, "单帧灰块只观察，先不重连"
        assert "灰块" in stream.last_error

        second = stream.read()
        assert second is None
        assert stream._reconnects == 1, stream.health
        assert "解码失败灰块" in stream.health["reconnect_reason"], stream.health
    finally:
        FRAME_OVERRIDE = []
    passed.append("S2 连续两帧解码失败灰块 -> 重连（单帧放过）")


def test_s2b_black_frame_is_not_garbage() -> None:
    global FRAME_OVERRIDE
    stream = make_stream()
    patch_open(stream, [])
    attach(stream, [])
    FRAME_OVERRIDE = [BLACK.copy()]
    try:
        frame = stream.read()
    finally:
        FRAME_OVERRIDE = []
    assert frame is not None, "正常黑场不能被当成解码失败帧丢掉"
    assert stream._reconnects == 0
    passed.append("S2b 正常黑场不误判为坏帧")


# --------------------------------------------------------------------------- S3
def test_s3_frozen_frames_reconnect() -> None:
    global FRAME_OVERRIDE
    stream = make_stream(frozen_timeout_s=0.3)
    patch_open(stream, [])
    attach(stream, [])
    same = NOISE.copy()
    FRAME_OVERRIDE = [same.copy() for _ in range(60)]
    try:
        got = []
        for _ in range(40):
            got.append(stream.read())
            if stream._reconnects:
                break
            time.sleep(0.05)
    finally:
        FRAME_OVERRIDE = []
    # 第一帧正常返回，之后画面完全不动累积到阈值才重连
    assert got[0] is not None
    assert stream._reconnects == 1, stream.health
    assert "未变化" in stream.health["reconnect_reason"], stream.health
    passed.append("S3 画面完全不变超过阈值 -> 重连")


# --------------------------------------------------------------------------- S4
def test_s4_ensure_fresh_rebuilds_after_age() -> None:
    stream = make_stream(max_age_s=0.15)
    reopened = patch_open(stream, [])
    attach(stream, [])

    assert stream.ensure_fresh() == "", "未到期不该重建"
    time.sleep(0.25)
    reason = stream.ensure_fresh()
    assert "连接寿命" in reason, reason
    assert stream._reconnects == 1
    assert len(reopened) == 1, "重建后应当立刻重开连接，不等 reconnect_interval"
    # 年龄清零，避免每轮 read 都触发一次重建
    assert stream.ensure_fresh() == ""
    passed.append("S4 连接寿命到期 -> 主动重建并立刻重连")


def test_s4b_max_age_zero_disables() -> None:
    stream = make_stream(max_age_s=0.0)
    patch_open(stream, [])
    attach(stream, [])
    time.sleep(0.05)
    assert stream.ensure_fresh() == ""
    assert stream._reconnects == 0
    passed.append("S4b max_age_s=0 关闭主动重建（向后兼容）")


# --------------------------------------------------------------------------- 首读刷旧帧
def test_s5_flush_on_first_read_after_reconnect() -> None:
    stream = make_stream(drain_frames=1, flush_frames=6)
    patch_open(stream, [])
    cap = attach(stream, [])
    stream.read()
    assert cap.grabs == 6, f"重建后首读应丢 6 帧旧数据，实际 {cap.grabs}"
    stream.read()
    assert cap.grabs == 7, "同一连接后续读取回到常规 drain_frames（1 帧）"
    passed.append("S5 重建后首读多丢旧帧，之后恢复常规 drain")


# --------------------------------------------------------------------------- worker 侧
def test_s6_sampler_uses_camera_max_age_and_guards_trigger() -> None:
    """连接寿命按摄像头配置优先于全局；老摄像头默认 180s；触发期不许重建。"""
    import tempfile

    from camwatch.db import Database
    from camwatch.models import Camera, CameraRule, EventRule, PipelineState, Space
    from camwatch.pipeline.sampler import CameraWorker
    from camwatch.streaming.synthetic import SyntheticStream
    from camwatch.vision.detector import StubDetector
    from camwatch.vision.vlm import StubVlm

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-health-"))
    settings = Settings(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        stream_max_age_s=123.0, stream_frozen_timeout_s=45.0,
        stream_max_consecutive_failures=4, prefetch_enabled=False,
    )
    db = Database(settings.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    rule = EventRule(
        id="fall", name="摔倒", trigger_classes=["person"], idle_interval_s=0.05,
        active_interval_s=0.02, window_s=0.2, pre_buffer_s=0.0, save_evidence=False,
    )

    def make_worker(cam: Camera) -> CameraWorker:
        return CameraWorker(
            cam, [rule], settings, db, StubDetector([["person"]]),
            StubVlm([{"is_event": False, "confidence": 0.1, "reason": "ok"}]),
            stream_factory=lambda: SyntheticStream(fps=40),
        )

    # 老摄像头（未设 stream_max_age_s）：模型默认 180s，行为与历史一致，不跟全局 123
    old_cam = Camera(name="old", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    assert old_cam.stream_max_age_s == 180.0, old_cam.stream_max_age_s
    old_worker = make_worker(old_cam)
    assert old_worker._stream.max_age_s == 180.0, old_worker._stream.max_age_s

    # 摄像头显式设值：优先于全局 settings（77 覆盖 123）
    cam = Camera(
        name="cam", space_id=space.id, stream_max_age_s=77.0,
        rules=[CameraRule(rule_id=rule.id)],
    )
    db.save_camera(cam)
    worker = make_worker(cam)
    # 假流允许赋值，配置应被透传
    assert worker._stream.max_age_s == 77.0, worker._stream.max_age_s
    assert worker._stream.frozen_timeout_s == 45.0
    assert worker._stream.max_consecutive_failures == 4

    # 摄像头设为 0：关闭周期重建，同样覆盖全局
    off_cam = Camera(name="off", space_id=space.id, stream_max_age_s=0.0)
    off_worker = make_worker(off_cam)
    assert off_worker._stream.max_age_s == 0.0, off_worker._stream.max_age_s

    rt = worker.runtimes[rule.id]
    rt.state = PipelineState.TRIGGERED
    assert worker._stream_is_safe_to_rebuild() is False, "触发期不允许断流"
    rt.state = PipelineState.IDLE
    assert worker._stream_is_safe_to_rebuild() is True
    passed.append("S6 连接寿命按摄像头配置优先 + 默认180 + 0关闭 + 触发期禁止重建")


def test_s7_single_source_latest_and_thumbnail():
    ring = FrameRing(30)
    source = SharedFrameSource(
        SyntheticStream(fps=60), thumb_ring=ring,
        thumbnail=lambda frame: frame[::4, ::4], prefetch_enabled=True, prefetch_fps=10,
    )
    source.start()
    deadline = time.time() + 2
    while time.time() < deadline and source.health()["decoded_frames"] < 8:
        time.sleep(0.01)
    first = source.latest()
    time.sleep(0.03)
    second = source.latest()
    source.stop()
    health = source.health()
    assert first and second and second.frame_id > first.frame_id, "最新帧应持续前进"
    assert len(ring) >= 1, "同一条流应同时生成预取小图"
    assert health["rtsp_connections"] == 1 and health["prefetch_frames"] >= 1
    assert health["thread_alive"] is False, "停止后取帧线程必须退出"

    class PropertyHealthStream(SyntheticStream):
        @property
        def health(self):
            return {"opened_age_s": 12.3, "reconnects": 2, "reconnect_reason": "test"}

    property_source = SharedFrameSource(PropertyHealthStream(fps=30))
    property_health = property_source.health()
    assert property_health["opened_age_s"] == 12.3, "应兼容 VideoStream.health 属性"
    assert property_health["reconnects"] == 2
    passed.append("S7 单连接共享最新帧 + 同源预取 + 线程退出 + 健康字段")


def test_s8_stale_latest_rejected():
    source = SharedFrameSource(SyntheticStream(fps=60), max_frame_age_s=0.02)
    source.start()
    deadline = time.time() + 1
    while time.time() < deadline and source.latest() is None:
        time.sleep(0.005)
    source.stop()
    assert source.latest() is None, "停止或过旧帧不得交给识别线程"
    passed.append("S8 过旧最新帧拒绝")


def test_s9_buffer_delays_publish_without_stalling():
    """流缓冲：帧整体延迟 buffer_s 发布，且高速/突发流下不会卡死延迟管线。"""
    buffer_s = 0.35
    source = SharedFrameSource(SyntheticStream(fps=60), buffer_s=buffer_s)
    t0 = time.monotonic()
    source.start()
    deadline = time.time() + 3
    while time.time() < deadline and source.health()["decoded_frames"] == 0:
        time.sleep(0.01)
    first_delay = time.monotonic() - t0
    snap = source.latest()
    time.sleep(0.15)
    progressed = source.health()["decoded_frames"] > 1
    source.stop()
    health = source.health()
    assert first_delay >= buffer_s * 0.8, f"首帧发布过早：{first_delay:.2f}s < {buffer_s}s"
    assert snap is not None and progressed, "缓冲到点后应持续发布新帧"
    assert health["buffer_s"] == round(buffer_s, 2)
    assert health["thread_alive"] is False, "停止后取帧线程必须退出"

    # 无节拍的高速流：不能被"丢最旧帧"把队列卡在未到期状态（曾导致 decoded_frames 恒为 0）
    class BurstStream(SyntheticStream):
        def read(self, *, latest: bool = True):
            self._frame_no += 1
            return self._render(self._frame_no)

    fast = SharedFrameSource(BurstStream(), buffer_s=0.2)
    fast.start()
    deadline = time.time() + 2
    while time.time() < deadline and fast.health()["decoded_frames"] == 0:
        time.sleep(0.02)
    fast_health = fast.health()
    fast.stop()
    assert fast_health["decoded_frames"] > 0, "高速流下延迟发布不应失效"
    passed.append("S9 流缓冲延迟发布 + 高速流不卡死")


if __name__ == "__main__":
    test_s1_consecutive_grab_failures_reconnect()
    test_s2_garbage_frames_reconnect()
    test_s2b_black_frame_is_not_garbage()
    test_s3_frozen_frames_reconnect()
    test_s4_ensure_fresh_rebuilds_after_age()
    test_s4b_max_age_zero_disables()
    test_s5_flush_on_first_read_after_reconnect()
    test_s6_sampler_uses_camera_max_age_and_guards_trigger()
    test_s7_single_source_latest_and_thumbnail()
    test_s8_stale_latest_rejected()
    test_s9_buffer_delays_publish_without_stalling()
    print("PASS:", " / ".join(passed))
