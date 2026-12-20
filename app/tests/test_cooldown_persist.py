"""冷却迁移与跨进程持久化回归自测。

运行：cd app && .venv/bin/python tests/test_cooldown_persist.py

覆盖：
  A  worker 重建时按 rule_id 迁移在途冷却（export/restore），新 runtime 仍在冷却；
  B  开关关闭：命中冷却照样写库（记录完整），但冷启动时不使用库记录；
  C  开关开启：命中冷却写库，"进程重启"（新 db/worker）后恢复未到期冷却；
  D  库里过期的冷却记录不会被恢复；
  E  Supervisor.sync() 因配置变化重建 worker 时，冷却不丢失（复现线上根因）。
  F  开关由 0 切到 1：0 时记录的冷却，改为 1 重启后被恢复（用户场景）。
  G  per-rule 状态带 cooldown_until_wall，进入/退出冷却时同步；
  H  worker.reset_cooldown 清内存、清库、回巡检，并清理瞬态重试；
  I  Supervisor.reset_cooldown 透传，worker 未运行时也能清库；
  K  摄像头级重置只清该摄像头全部规则，另一摄像头同规则冷却保持不变；
  L  全局 VLM 队列繁忙只让本规则等待重试，不进入事件冷却、不丢原窗口。
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                          # noqa: E402
from camwatch.db import Database                              # noqa: E402
from camwatch.models import (                                 # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, Space,
)
from camwatch.pipeline.sampler import CameraWorker            # noqa: E402
from camwatch.pipeline.supervisor import Supervisor           # noqa: E402
from camwatch.vision.detector import StubDetector             # noqa: E402
from camwatch.vision.vlm import StubVlm, VlmVerdict            # noqa: E402

passed: list[str] = []


class FakeStream:
    is_opened = False
    health: dict = {}

    def close(self): pass
    def open(self): return True
    def read(self, latest=False): return None


def make_env(**kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-cd-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
                 stream_buffer_s=0.0, **kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space, tmp


def make_rule(rid="fall", cooldown_s=30.0, **kw) -> EventRule:
    base = dict(
        id=rid, name=rid, trigger_classes=["person"], object_min_confidence=0.3,
        idle_interval_s=0.02, active_interval_s=0.01, pre_buffer_s=0.0,
        window_s=0.05, vlm_max_frames=3, cooldown_s=cooldown_s,
        confidence_threshold=0.5, save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


def make_worker(rule, s, db, space, cam=None, **kw):
    if cam is None:
        cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}])
    w = CameraWorker(
        cam, [rule], s, db, StubDetector([["person"]]), vlm,
        stream_factory=lambda: FakeStream(), **kw,
    )
    return w, cam, vlm


def test_export_restore():
    """A：在途冷却导出后恢复到新 runtime，仍处于 COOLDOWN 且剩余时间基本保留。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=30.0)
    w, cam, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 30.0)                 # 进入 30s 冷却
    assert rt.state == PipelineState.IDLE      # _set_cooldown 只设时间，不动 state（由调用方设）
    rt.state = PipelineState.COOLDOWN

    saved = w.export_cooldowns()
    assert "fall" in saved and saved["fall"]["mono_remaining"] > 28

    # 模拟重建：全新 worker + 空 runtime，恢复后应进入冷却
    w2, _, _ = make_worker(rule, s, db, space)
    rt2 = w2.runtimes["fall"]
    assert rt2.state == PipelineState.IDLE or rt2.state == PipelineState.CONNECTING
    n = w2.restore_cooldowns(saved)
    assert n == 1, "应恢复 1 条冷却"
    assert rt2.state == PipelineState.COOLDOWN, "恢复后应处于 COOLDOWN"
    assert 28 < rt2.cooldown_until - time.monotonic() <= 30.5
    assert rt2.cooldown_until_wall > time.time() + 28

    w.stop(); w2.stop(); db.close()
    passed.append("A 冷却按 rule_id 迁移（export/restore）")


def test_persist_off():
    """B：开关关闭时命中冷却照样写库（记录完整），但冷启动不使用库记录。"""
    s, db, space, _ = make_env(cooldown_persist=False)
    rule = make_rule(cooldown_s=30.0)
    w, cam, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 30.0)
    until = db.get_cooldown(cam.id, "fall")
    assert until > time.time() + 25, "开关关闭也应写库（记录完整，供日后开关切到 1 时使用）"

    # 冷启动：开关关闭，即便库里有未到期记录，也不恢复使用
    w2, _, _ = make_worker(rule, s, db, space)
    w2.start()
    rt2 = w2.runtimes["fall"]
    assert rt2.state != PipelineState.COOLDOWN, "开关关闭：即使库有记录也不恢复"
    w.stop(); w2.stop(); db.close()
    passed.append("B 开关关闭：写库但不使用")


def test_persist_on_restart():
    """C：开关开启时命中冷却写库，模拟进程重启（新 db 句柄/新 worker）恢复未到期冷却。"""
    s, db, space, tmp = make_env(cooldown_persist=True)
    rule = make_rule(cooldown_s=60.0)
    w, cam, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 60.0)
    until = db.get_cooldown(cam.id, "fall")
    assert until > time.time() + 55, "开关开启应写入墙上截止到库"
    w.stop(); db.close()

    # 模拟进程重启：重新打开库句柄，用同一个 camera id 新建 worker 并 start
    db2 = Database(s.db_path)
    w2, _, _ = make_worker(rule, s, db2, space, cam=cam)
    w2.start()
    rt2 = w2.runtimes["fall"]
    assert rt2.state == PipelineState.COOLDOWN, "冷启动应从库恢复冷却"
    assert 55 < rt2.cooldown_until - time.monotonic() <= 61
    w2.stop(); db2.close()
    passed.append("C 开关开启：写库且跨进程恢复")


def test_expired_not_restored():
    """D：库里已过期的冷却记录不会被恢复。"""
    s, db, space, _ = make_env(cooldown_persist=True)
    rule = make_rule(cooldown_s=30.0)
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    db.set_cooldown(cam.id, "fall", time.time() - 5)   # 5 秒前就到期
    w, _, _ = make_worker(rule, s, db, space)
    w.start()
    assert w.runtimes["fall"].state != PipelineState.COOLDOWN, "过期冷却不应恢复"
    assert db.get_cooldown(cam.id, "fall") == 0.0, "过期记录应被过滤"
    w.stop(); db.close()
    passed.append("D 过期冷却不恢复")


def test_supervisor_rebuild():
    """E：Supervisor.sync() 因规则参数变化重建 worker 时，冷却不丢失（线上根因）。"""
    s, db, space, _ = make_env(cooldown_persist=False)
    rule = make_rule(cooldown_s=30.0)
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)

    vlm = StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}])
    sup = Supervisor(s, db, StubDetector([["person"]]), vlm,
                     stream_factory=lambda: FakeStream())
    states = sup.sync(autostart=True)
    assert cam.id in sup.workers
    w_old = sup.workers[cam.id]
    rt_old = w_old.runtimes["fall"]
    w_old._set_cooldown(rt_old, 30.0)
    rt_old.state = PipelineState.COOLDOWN
    assert states[cam.id] is not None

    # 改规则参数 → 签名变化 → sync 重建 worker
    changed = rule.model_copy(update={"confidence_threshold": 0.55})
    db.save_rule(changed)
    sup.sync(autostart=True)
    w_new = sup.workers[cam.id]
    assert w_new is not w_old, "应重建 worker"
    rt_new = w_new.runtimes["fall"]
    assert rt_new.state == PipelineState.COOLDOWN, "重建后冷却应保持"
    assert rt_new.cooldown_until - time.monotonic() > 28, "重建后剩余冷却应基本保留"
    sup.stop_all(); db.close()
    passed.append("E 配置热更新重建 worker 冷却不丢失")


def test_switch_off_then_on():
    """F：开关=0 时触发事件写入冷却，切到 1 后重启能恢复该冷却（用户场景）。"""
    # 阶段一：开关=0，命中写库（但不使用）
    s_off, db, space, _ = make_env(cooldown_persist=False)
    rule = make_rule(cooldown_s=60.0)
    w, cam, _ = make_worker(rule, s_off, db, space)
    w._set_cooldown(w.runtimes["fall"], 60.0)
    saved_until = db.get_cooldown(cam.id, "fall")
    assert saved_until > time.time() + 55, "开关=0 也必须把冷却写库"
    w.stop(); db.close()

    # 阶段二：开关切到 1，模拟进程重启（新 db 句柄 / 新 settings / 新 worker）
    s_on = Settings(db_path=s_off.db_path, evidence_dir=s_off.evidence_dir,
                    stream_buffer_s=0.0, cooldown_persist=True)
    db2 = Database(s_off.db_path)
    w2, _, _ = make_worker(rule, s_on, db2, space, cam=cam)
    w2.start()
    rt2 = w2.runtimes["fall"]
    assert rt2.state == PipelineState.COOLDOWN, "开关切到 1 后应恢复开关=0 时记录的冷却"
    assert abs(rt2.cooldown_until_wall - saved_until) < 0.5, "恢复的墙上截止应与记录一致"
    assert 55 < rt2.cooldown_until - time.monotonic() <= 61
    w2.stop(); db2.close()
    passed.append("F 开关 0→1：切换前记录的冷却被恢复")


def test_status_cooldown_field():
    """G：per-rule 状态携带冷却墙上截止，供前端实时倒计时。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=30.0)
    w, _, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 30.0)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "测试冷却")
    entry = next(x for x in w.get_status().rules if x["rule_id"] == "fall")
    assert entry["cooldown_until_wall"] > time.time() + 25

    w._clear_cooldown(rt)
    w._set_rule_state(rt, PipelineState.IDLE, "测试结束")
    entry = next(x for x in w.get_status().rules if x["rule_id"] == "fall")
    assert entry["cooldown_until_wall"] == 0.0, "退出冷却后状态字段应归零"
    w.stop(); db.close()
    passed.append("G 状态携带冷却截止时间")


def test_worker_reset_cooldown():
    """H：手动重置冷却同时清内存、清库、回巡检，并清理瞬态重试。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=30.0)
    w, cam, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 30.0)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "测试冷却")
    rt.retry_pending = True
    rt.retry_frames = [object()]
    assert db.get_cooldown(cam.id, "fall") > 0

    result = w.reset_cooldown("fall")
    assert result["was_cooling"] is True and result["reset"] is True
    assert rt.state == PipelineState.IDLE
    assert rt.cooldown_until == 0.0 and rt.cooldown_until_wall == 0.0
    assert not rt.retry_pending and not rt.retry_frames
    assert db.get_cooldown(cam.id, "fall") == 0.0
    entry = next(x for x in w.get_status().rules if x["rule_id"] == "fall")
    assert entry["state"] == "idle" and entry["cooldown_until_wall"] == 0.0

    assert w.reset_cooldown("no-such")["reset"] is False
    w.stop(); db.close()
    passed.append("H 手动重置冷却（内存+库+状态）")


def test_supervisor_reset_cooldown():
    """I：Supervisor 透传重置；worker 不存在时也能清掉库记录。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=30.0)
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    sup = Supervisor(s, db, StubDetector([["person"]]),
                     StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
                     stream_factory=lambda: FakeStream())
    sup.sync(autostart=False)
    w = sup.workers[cam.id]
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 30.0)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "测试冷却")

    result = sup.reset_cooldown(cam.id, "fall")
    assert result["was_cooling"] is True
    assert rt.state == PipelineState.IDLE
    assert db.get_cooldown(cam.id, "fall") == 0.0

    # worker 不存在：仍应清理库记录，避免日后启动被误恢复
    db.set_cooldown("missing-worker", "fall", time.time() + 30)
    result = sup.reset_cooldown("missing-worker", "fall")
    assert result["reset"] is True and result["reason"] == "worker_not_running"
    assert db.get_cooldown("missing-worker", "fall") == 0.0
    sup.stop_all(); db.close()
    passed.append("I Supervisor 重置冷却")


def test_camera_reset_isolated_between_cameras():
    """K：A 摄像头重置全部规则，不得影响 B 摄像头同规则冷却。"""
    s, db, space, _ = make_env()
    rules = [make_rule("fall", 30.0), make_rule("stranger", 30.0)]
    for rule in rules:
        db.save_rule(rule)
    cams = [
        Camera(name="A", space_id=space.id, rules=[CameraRule(rule_id=r.id) for r in rules]),
        Camera(name="B", space_id=space.id, rules=[CameraRule(rule_id=r.id) for r in rules]),
    ]
    for cam in cams:
        db.save_camera(cam)
    sup = Supervisor(s, db, StubDetector([["person"]]),
                     StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
                     stream_factory=lambda: FakeStream())
    sup.sync(autostart=False)
    wa, wb = (sup.workers[cam.id] for cam in cams)
    for w in (wa, wb):
        for rt in w.runtimes.values():
            w._set_cooldown(rt, 30.0)
            w._set_rule_state(rt, PipelineState.COOLDOWN, "测试冷却")

    b_before = {rid: rt.cooldown_until_wall for rid, rt in wb.runtimes.items()}
    result = sup.reset_camera_cooldowns(cams[0].id)
    assert result["reset"] is True and result["reset_count"] == 2
    assert result["was_cooling_count"] == 2
    assert all(rt.state == PipelineState.IDLE and rt.cooldown_until_wall == 0.0
               for rt in wa.runtimes.values())
    assert all(db.get_cooldown(cams[0].id, rid) == 0.0 for rid in b_before)
    assert {rid: rt.cooldown_until_wall for rid, rt in wb.runtimes.items()} == b_before
    assert all(rt.state == PipelineState.COOLDOWN for rt in wb.runtimes.values())
    assert all(db.get_cooldown(cams[1].id, rid) > time.time() for rid in b_before)

    # worker 不存在时，清理该摄像头全部历史记录（含过期记录），仍不影响另一路。
    db.set_cooldown("missing-worker", "fall", time.time() - 1)
    db.set_cooldown("missing-worker", "stranger", time.time() + 30)
    result = sup.reset_camera_cooldowns("missing-worker")
    assert result["reset_count"] == 2
    assert all(item["reason"] == "worker_not_running" for item in result["rules"])
    assert db.get_cooldown_rule_ids("missing-worker") == []
    assert all(db.get_cooldown(cams[1].id, rid) > time.time() for rid in b_before)
    sup.stop_all(); db.close()
    passed.append("K 摄像头级重置与其他摄像头隔离")


def test_queue_contention_does_not_cooldown_other_camera():
    """L：另一摄像头占用 VLM 导致队列满时，本路保留窗口等待，不进入 COOLDOWN。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=30.0)
    w, _, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    frame = object()
    rt.window = [frame]
    rt.retry_frames = [frame]
    launched = []
    w._launch_vlm = lambda runtime, frames: launched.append(list(frames))

    for error_class in ("queue_full", "queue_timeout"):
        w._finish_vlm(rt, VlmVerdict(
            False, 0.0, "", {}, error="busy", retryable=True, error_class=error_class,
        ))
        assert rt.state == PipelineState.TRIGGERED
        assert rt.cooldown_until == 0.0 and rt.cooldown_until_wall == 0.0
        assert db.get_cooldown(w.camera.id, "fall") == 0.0
        assert rt.retry_pending and rt.retry_frames == [frame]
        assert rt.resource_wait_until > time.monotonic()

    w._expire_cooldowns(time.monotonic() + 10.0)
    assert rt.state == PipelineState.VLM
    assert rt.resource_wait_until == 0.0
    assert launched == [[frame]]

    # 降级探测遇到同样的队列竞争，也不能落入事件冷却。
    rt.probe_pending = True
    rt.vlm_degraded = True
    w._finish_probe(rt, VlmVerdict(
        False, 0.0, "", {}, error="busy", retryable=True, error_class="queue_timeout",
    ))
    assert rt.state == PipelineState.TRIGGERED
    assert rt.cooldown_until == 0.0 and rt.resource_wait_until > time.monotonic()
    w.stop(); db.close()
    passed.append("L 队列竞争不进入事件冷却且保留事件窗口")


def test_cooldown_expires_without_frames():
    """J：没有新帧时普通冷却也按期退出；待重试窗口不被提前清掉。"""
    s, db, space, _ = make_env()
    rule = make_rule(cooldown_s=0.05)
    w, _, _ = make_worker(rule, s, db, space)
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 0.05)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "自测冷却")
    w._expire_cooldowns(time.monotonic() + 1.0)
    assert rt.state == PipelineState.IDLE
    assert rt.cooldown_until == 0.0 and rt.cooldown_until_wall == 0.0

    rt.retry_pending = True
    rt.retry_frames = [object()]
    w._set_cooldown(rt, 0.05)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "等待重试")
    w._expire_cooldowns(time.monotonic() + 1.0)
    assert rt.state == PipelineState.COOLDOWN and rt.retry_pending
    w.stop(); db.close()
    passed.append("J 无新帧时冷却独立到期，重试窗口保留")


if __name__ == "__main__":
    test_export_restore()
    test_persist_off()
    test_persist_on_restart()
    test_expired_not_restored()
    test_supervisor_rebuild()
    test_switch_off_then_on()
    test_status_cooldown_field()
    test_worker_reset_cooldown()
    test_supervisor_reset_cooldown()
    test_camera_reset_isolated_between_cameras()
    test_queue_contention_does_not_cooldown_other_camera()
    test_cooldown_expires_without_frames()
    print("\n".join(f"  PASS  {p}" for p in passed))
    print(f"\n全部通过：{len(passed)} 项")
