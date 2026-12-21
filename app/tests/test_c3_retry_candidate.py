"""块① 错误分类重试 + 块② C3 全局 VLM 队列 + 块③ 候选事件建模 的回归自测。

运行：
    cd app && .venv/bin/python tests/test_c3_retry_candidate.py

全部用 stub / 临时目录 / 假流，不需要真实摄像头、模型或 Ollama。
  R1 VLM 错误分类：429/5xx/网络=可重试；400/404/JSON/缺依赖=确定性
  R2 瞬态失败→短重试(COOLDOWN + retry_pending)；确定性失败→硬失败回巡检
  R3 确定性失败时先发候选被标记 failed（不再 pending 悬挂）
  R4 重试复用同一帧窗口，不重走门控、不重发候选、candidate id 不被覆盖
  C3-1 全局队列：并发上限生效；关闭时透传；溢出按优先级挤占/丢弃
  C3-2 全局队列：5 并发只放行 max_concurrency 个在途，低优先级被 queue_full
  CAND-1 候选独立事件类型 xxx_candidate + is_candidate 一等字段
  CAND-2 candidate_notify=False：粗判只落本地(coarse_only)不告警；VLM 命中补发正式告警
  CAND-3 candidate_notify=False 未命中：静默标 false_positive，全程零通知
  CAND-4 发新候选前旧 pending 被标 superseded（竞态防泄漏）
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                        # noqa: E402
from camwatch.db import Database                            # noqa: E402
from camwatch.models import (                               # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, ReviewStatus, Space,
)
from camwatch.pipeline.sampler import CameraWorker           # noqa: E402
from camwatch.vision.detector import Detection, StubDetector  # noqa: E402
from camwatch.vision.vlm import (                            # noqa: E402
    StubVlm, VlmVerdict, classify_vlm_error,
)
from camwatch.vision.vlm_executor import GlobalVlmExecutor   # noqa: E402

passed: list[str] = []


class FakeStream:
    is_opened = False
    health: dict = {}

    def close(self):
        pass

    def open(self):
        return True

    def read(self, latest=False):
        return None


def make_env(**kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-c3-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"), **kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space


def make_worker(rule, db, space, s, *, vlm=None, on_incident=None):
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    return CameraWorker(
        cam, [rule], s, db,
        StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
        stream_factory=lambda: FakeStream(),
        on_incident=on_incident,
    )


def _person_det():
    return [Detection(class_name="person", confidence=0.9, bbox=(0, 0, 16, 16))]


def _fast_rule(**kw):
    base = dict(
        id="fall", name="摔倒", trigger_classes=["person"], use_pose=False,
        idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05,
        pre_buffer_s=0.0, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


# --------------------------------------------------------------------------- R1
def test_r1_error_classification():
    assert classify_vlm_error("HTTP 503: overloaded", 503) == (True, "http_transient")
    assert classify_vlm_error("HTTP 429: rate limit", 429) == (True, "http_transient")
    assert classify_vlm_error("HTTP 400: exceeds context", 400) == (False, "http_permanent")
    assert classify_vlm_error("HTTP 404: no model", 404) == (False, "http_permanent")
    assert classify_vlm_error("ReadTimeout: connect timed out")[0] is True
    assert classify_vlm_error("VLM 未返回 JSON: xxx") == (False, "parse")
    assert classify_vlm_error("未安装 httpx")[0] is False
    passed.append("R1 错误分类（瞬态 vs 确定性）")


# --------------------------------------------------------------------------- R2
def test_r2_transient_retry_vs_permanent_hardfail():
    s, db, space = make_env(vlm_error_retry_s=1.0)
    rule = _fast_rule(use_pose=False)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    now = time.monotonic()

    # 瞬态错误（503）：进短重试 COOLDOWN，并标记 retry_pending（有缓存帧时）
    rt.retry_frames = [np.zeros((8, 8, 3), dtype=np.uint8)]
    w._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 503: busy",
                                 retryable=True, error_class="http_transient"))
    assert rt.state == PipelineState.COOLDOWN
    assert rt.retry_pending is True, "瞬态错误应标记重试"
    assert rt.cooldown_until - now <= 1.2, "不应进入规则长冷却"
    assert w.get_status().vlm_retries >= 1

    # 确定性错误（400）：硬失败，直接回巡检，不重试
    rt2 = w.runtimes["fall"]
    rt2.retry_pending = False
    w._finish_vlm(rt2, VlmVerdict(False, 0.0, "", {}, error="HTTP 400: bad",
                                  retryable=False, error_class="http_permanent"))
    assert rt2.state == PipelineState.IDLE, "确定性错误应回巡检而非重试"
    assert rt2.retry_pending is False
    assert w.get_status().vlm_hard_failures >= 1
    w.stop(); db.close()
    passed.append("R2 瞬态→短重试；确定性→硬失败回巡检")


# --------------------------------------------------------------------------- R3
def test_r3_permanent_fail_marks_candidate_failed():
    s, db, space = make_env()
    rule = _fast_rule(candidate_first=True)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    assert rt.candidate_incident_id
    w._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 404: no model",
                                 retryable=False, error_class="http_permanent"))
    assert rt.candidate_incident_id == "", "硬失败应清理候选 id"
    items = db.list_incidents()
    assert len(items) == 1
    assert items[0].review_status == ReviewStatus.FAILED.value
    w.stop(); db.close()
    passed.append("R3 确定性失败→候选标记 failed（不悬挂）")


# --------------------------------------------------------------------------- R4
def test_r4_retry_reuses_frames_no_new_candidate():
    s, db, space = make_env(vlm_error_retry_s=0.05)
    rule = _fast_rule(candidate_first=True)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    cid = rt.candidate_incident_id
    assert cid
    # 模拟一次 VLM 提交：缓存帧
    rt.retry_frames = [frame]
    # 瞬态失败 → retry_pending，候选 id 保留
    w._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="HTTP 503: busy",
                                 retryable=True, error_class="http_transient"))
    assert rt.retry_pending and rt.candidate_incident_id == cid
    assert len(db.list_incidents()) == 1, "重试不应发新候选"

    # 冷却到期 → _step_rule 走 COOLDOWN 分支重试（复用同一帧，不重走门控）
    w._step_rule(rt, t0 + 1.0, frame, _person_det(), t0 + 1.0)
    assert rt.state == PipelineState.VLM, "重试应直接进入 VLM 而非重走门控"
    assert len(db.list_incidents()) == 1, "重试仍不应新建候选"
    assert rt.candidate_incident_id == cid, "重试不应覆盖候选 id"
    w.stop(); db.close()
    passed.append("R4 重试复用同一帧、不重走门控、不重发候选")


# --------------------------------------------------------------------------- C3-1
class _SlowVlm:
    def __init__(self):
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0
        self.lock = threading.Lock()

    def analyze(self, frames, prompt, schema, **kw):
        with self.lock:
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            self.calls += 1
        time.sleep(0.05)
        with self.lock:
            self.inflight -= 1
        return VlmVerdict(True, 0.9, "ok", {})


def test_c3_1_concurrency_and_passthrough():
    inner = _SlowVlm()
    # 关闭：透传
    off = GlobalVlmExecutor(inner, enabled=False)
    assert off.analyze([1], "p", {}).is_event is True
    assert off.stats()["enabled"] is False

    # 开启：并发上限 1
    ex = GlobalVlmExecutor(inner, enabled=True, max_concurrency=1, queue_max=8)
    ts = [threading.Thread(target=lambda i=i: ex.analyze([i], "p", {})) for i in range(4)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert inner.max_inflight == 1, f"并发应被限制为 1，实际 {inner.max_inflight}"
    assert ex.stats()["completed"] == 4
    ex.close(); off.close()
    passed.append("C3-1 全局队列并发上限 + 关闭透传")


# --------------------------------------------------------------------------- C3-2
def test_c3_2_overflow_priority():
    inner = _SlowVlm()
    ex = GlobalVlmExecutor(inner, enabled=True, max_concurrency=1, queue_max=2)
    results = {}
    barrier = threading.Barrier(5)

    def call(prio, label):
        barrier.wait()
        v = ex.analyze([label], "p", {}, priority=prio)
        results[label] = (v.ok, v.error_class)

    ts = [threading.Thread(target=call, args=(p, l)) for p, l in
          [(40, "a"), (30, "b"), (40, "c"), (5, "d"), (10, "e")]]
    for t in ts: t.start()
    for t in ts: t.join()
    st = ex.stats()
    # 容量约束是「瞬时」的：同刻最多 1 在途 + 2 等待。dispatcher 会不断取走任务
    # 腾出队列位，因此完成总数可以 >3（实测常见 3~4）——不能用「总完成数」当容量。
    # 真正的容量不变式是 max_inflight / max_queued（已由调度器记录）。
    assert st["max_inflight"] <= 1, f"并发上限应为 1，实际 {st['max_inflight']}"
    assert st["max_queued"] <= 2, f"等待位上限应为 2，实际 {st['max_queued']}"
    assert st["completed"] >= 2, f"并发1+队列2 至少应完成 2 个，实际 {st}"
    assert any(v[1] == "queue_full" for v in results.values()), "溢出应返回 queue_full"
    # 守恒：5 次提交 ∈ 完成 / 被高优先级挤占 / 队列满被丢弃
    assert st["completed"] + st["displaced"] + st["dropped"] == 5, f"任务数不守恒: {st}"
    # 最高优先级 a/c 应被保留（不被低优先级挤掉）
    assert results["a"][0] and results["c"][0], f"高优先级应优先完成: {results}"
    ex.close()
    passed.append("C3-2 队列满按优先级挤占/丢弃")


# --------------------------------------------------------------------------- CAND-1/2/3/4
def test_cand_1_independent_type_and_field():
    s, db, space = make_env()
    rule = _fast_rule(candidate_first=True, candidate_notify=True)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    items = db.list_incidents()
    assert len(items) == 1
    assert items[0].incident_type == "fall_candidate", "候选应使用独立事件类型"
    assert items[0].is_candidate is True
    assert items[0].review_status == ReviewStatus.PENDING.value
    assert items[0].coarse_notified is True
    w.stop(); db.close()
    passed.append("CAND-1 候选独立类型 + is_candidate 一等字段")


def test_cand_2_local_coarse_then_confirm_alert():
    s, db, space = make_env()
    rule = _fast_rule(candidate_first=True, candidate_notify=False)
    notified: list = []
    w = make_worker(rule, db, space, s, on_incident=lambda inc: notified.append(inc))
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    # 粗判本地记录：落库但不告警
    assert len(notified) == 0, "粗判不发告警时不应通知"
    items = db.list_incidents()
    assert len(items) == 1
    assert items[0].review_status == ReviewStatus.COARSE_ONLY.value
    assert items[0].coarse_notified is False

    # VLM 命中 → 升级正式事件并补发告警
    w._finish_vlm(rt, VlmVerdict(True, 0.9, "确认摔倒", {}))
    assert len(notified) == 1, "VLM 命中后应补发一次正式告警"
    assert notified[0].incident_type == "fall", "补发应是正式事件类型"
    items2 = db.list_incidents()
    assert len(items2) == 2, "粗判记录 + 正式事件各一条"
    statuses = {i.incident_type: i.review_status for i in items2}
    assert statuses["fall_candidate"] == ReviewStatus.CONFIRMED.value
    w.stop(); db.close()
    passed.append("CAND-2 粗判本地→VLM命中补发正式告警")


def test_cand_3_local_coarse_miss_silent():
    s, db, space = make_env()
    rule = _fast_rule(candidate_first=True, candidate_notify=False)
    notified: list = []
    w = make_worker(rule, db, space, s, on_incident=lambda inc: notified.append(inc))
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    w._finish_vlm(rt, VlmVerdict(False, 0.2, "只是沙发", {}))
    assert len(notified) == 0, "粗判本地 + 未命中应全程零通知"
    items = db.list_incidents()
    assert len(items) == 1, "不应产生正式事件"
    assert items[0].review_status == ReviewStatus.FALSE_POSITIVE.value
    w.stop(); db.close()
    passed.append("CAND-3 粗判本地+未命中→静默误报零通知")


def test_cand_4_supersede_stale_pending():
    s, db, space = make_env()
    rule = _fast_rule(candidate_first=True, candidate_notify=True)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype=np.uint8)

    w._step_rule(rt, t0, frame, _person_det(), t0)
    first_id = rt.candidate_incident_id
    assert first_id
    # 异常路径：候选尚未复核就再次触发门控 → 旧候选应被标 superseded，不悬挂
    rt.state = PipelineState.IDLE
    rt.last_eval_ts = 0.0
    w._step_rule(rt, t0 + 10, frame, _person_det(), t0 + 10)
    assert rt.candidate_incident_id and rt.candidate_incident_id != first_id
    old = next(i for i in db.list_incidents() if i.id == first_id)
    assert old.review_status == ReviewStatus.SUPERSEDED.value, "旧候选应标 superseded"
    w.stop(); db.close()
    passed.append("CAND-4 新候选取代旧 pending（superseded）")


if __name__ == "__main__":
    test_r1_error_classification()
    test_r2_transient_retry_vs_permanent_hardfail()
    test_r3_permanent_fail_marks_candidate_failed()
    test_r4_retry_reuses_frames_no_new_candidate()
    test_c3_1_concurrency_and_passthrough()
    test_c3_2_overflow_priority()
    test_cand_1_independent_type_and_field()
    test_cand_2_local_coarse_then_confirm_alert()
    test_cand_3_local_coarse_miss_silent()
    test_cand_4_supersede_stale_pending()
    print("PASS:", " / ".join(passed))
