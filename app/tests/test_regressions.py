"""ASSESSMENT_2026-12-13 修复回归自测。

运行：
    cd app && .venv/bin/python tests/test_regressions.py

覆盖本轮修掉的缺陷，全部用 stub / 临时目录，不需要真实摄像头、模型或 Ollama：
  D1  VLM 等待期不驱动识别采样与 YOLO（后台解码继续）
  D2  pose_since 放行后清零，持续确认每次都重新累计
  D3  face=None 时门控退回 P0（纯 VLM）
  D4  人脸阈值统一由规则级 face_threshold 传入
  D5  姿态/人脸逐框评估（家人+陌生人同框、多人中一人倒地）
  D6  窗口预取帧按来源统计（pre_buffer_s=0 恒为 0）
  D7  VLM 失败短重试 + 降级标记，恢复后自动清除
  D8  仅命中后冷却，未命中立即回巡检
  D9  拉流探测有硬超时
  D10 单 RTSP 连接：预取与主循环共享同一取帧线程
  D11 登录鉴权 + 服务令牌 Bearer（健康检查放行、受保护接口 401/200）
  D12 overrides 白名单与类型校验
  D15 VLM 上下文预算裁帧、错误正文可观测（本地 Ollama 8 帧 400 的回归）
  D16 通用 YOLO 漏检 person 时，摔倒规则仍由姿态模型独立触发
  D17 CAMWATCH_VLM_ENABLED 默认开启；关闭时保留采样与门控，仅跳过 VLM
  D18 采样周期数值边界与跨字段关联校验（USER_GUIDE §6.2.1/6.2.2）
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import wait_until                             # noqa: E402

from camwatch.config import Settings                        # noqa: E402
from camwatch.db import Database                            # noqa: E402
from camwatch.models import (                               # noqa: E402
    Camera, CameraRule, EventRule, PipelineState, Space, TriggerMode,
)
from camwatch.db import _default_rules                        # noqa: E402
from camwatch.pipeline.sampler import CameraWorker, _pick_pose_frames  # noqa: E402
from camwatch.pipeline.ring import FrameItem                 # noqa: E402
from camwatch.pipeline.supervisor import validate_overrides   # noqa: E402
from camwatch.streaming.source import VideoStream             # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream      # noqa: E402
from camwatch.vision.detector import StubDetector             # noqa: E402
from camwatch.vision.face import StubFaceRecognizer           # noqa: E402
from camwatch.vision.pose import StubPoseEstimator            # noqa: E402
from camwatch.vision.vlm import StubVlm, VlmClient, VlmVerdict, _trim_frames  # noqa: E402

passed: list[str] = []


def make_env(**settings_kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-reg-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"), **settings_kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space


def fast_rule(rid="fall", **kw) -> EventRule:
    base = dict(
        id=rid, name=rid, trigger_classes=["person"], object_min_confidence=0.3,
        idle_interval_s=0.02, active_interval_s=0.01, pre_buffer_s=0.02,
        window_s=0.05, vlm_max_frames=3, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


def make_worker(rule, db, space, s, *, detector=None, vlm=None, pose=None, face=None,
                stream_factory=None, prefetch=False):
    if prefetch and rule.pre_buffer_s <= 0:
        # 让 worker 级 prefetch_enabled 打开：加一条带 pre_buffer 的规则
        extra = fast_rule("prefetch_probe", pre_buffer_s=0.3, use_pose=False, use_face=False)
        rules = [rule, extra]
    else:
        rules = [rule]
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=r.id) for r in rules])
    db.save_camera(cam)
    return CameraWorker(
        cam, rules, s, db,
        detector or StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "回归自测"}]),
        stream_factory=stream_factory or (lambda: SyntheticStream(fps=60)),
        pose=pose, face=face,
    )


# --------------------------------------------------------------------------- D1
class SlowVlm:
    """模拟慢 VLM：等待期间不应产生任何额外 YOLO 推理。"""

    def __init__(self, delay: float = 0.7) -> None:
        self.delay = delay
        self.calls = 0

    def analyze(self, frames, prompt, schema, **kwargs) -> VlmVerdict:
        self.calls += 1
        time.sleep(self.delay)
        return VlmVerdict(False, 0.1, "", {})


def test_d1_no_busy_yolo_during_vlm():
    s, db, space = make_env()
    rule = fast_rule(pre_buffer_s=0.0, window_s=0.02, cooldown_s=0.0)
    detector = StubDetector([["person"]])
    # VLM 延迟放大到 2.5s：观测窗口（0.3s）即使被调度拖慢也有足够余量，不会误判成"VLM 期仍在采样"
    w = make_worker(rule, db, space, s, detector=detector, vlm=SlowVlm(2.5))
    rt = w.runtimes["fall"]
    rt.state = PipelineState.VLM
    assert w._next_due(time.monotonic()) is None, "VLM 状态不应产生取帧节拍"
    rt.state = PipelineState.IDLE
    rt.last_eval_ts = 0.0

    w.start()
    try:
        entered = wait_until(
            lambda: w.get_status().state == PipelineState.VLM, timeout=8.0,
        )
        assert entered, f"应进入 VLM 等待态，实际 {w.get_status().state}"
        before = (w.get_status().samples_total, detector.calls)
        time.sleep(0.3)   # VLM 仍在等待（延迟 2.5s）
        after = (w.get_status().samples_total, detector.calls)
    finally:
        w.stop()
        db.close()
    assert after[0] - before[0] <= 1, f"VLM 等待期不应继续取帧: {before} -> {after}"
    assert after[1] - before[1] <= 1, f"VLM 等待期不应跑无效 YOLO: {before} -> {after}"
    passed.append("D1 VLM 等待期不空转（取帧/YOLO 不再暴涨）")


# --------------------------------------------------------------------------- D2
def test_d2_pose_since_reset():
    s, db, space = make_env()
    rule = fast_rule(use_pose=True, pose_confirm_s=0.05, pose_fall_threshold=0.6)
    pose = StubPoseEstimator([{"is_fall": True, "score": 0.9}])
    w = make_worker(rule, db, space, s, pose=pose)
    rt = w.runtimes["fall"]
    frame = object()
    t0 = time.monotonic()
    # 第一次：确认后放行，pose_since 必须清零
    ok, _ = w._pose_gate(rt, t0, frame, [])
    assert not ok, "首帧只算疑似，不应立即放行"
    ok, _ = w._pose_gate(rt, t0 + 0.06, frame, [])
    assert ok and rt.pose_since == 0.0 and rt.pose_hits == 0, "放行后必须清零"
    held_1 = rt.gate_notes["pose"]["held_s"]
    # 第二次：从零重新累计，held_s 不应接着上一次单调增长
    w._pose_gate(rt, t0 + 10.0, frame, [])
    ok, _ = w._pose_gate(rt, t0 + 10.06, frame, [])
    assert ok, "第二次确认也应放行"
    held_2 = rt.gate_notes["pose"]["held_s"]
    assert abs(held_1 - held_2) < 0.03 and held_2 <= 0.2, (
        f"held_s 不应单调递增: {held_1} -> {held_2}"
    )
    w.stop()
    db.close()
    passed.append("D2 pose_since 放行后清零（held_s 不再单调递增）")


# --------------------------------------------------------------------------- D3/D4/D5
def test_d3_face_none_falls_back():
    s, db, space = make_env()
    rule = fast_rule(use_face=True)
    w = make_worker(rule, db, space, s, face=None)
    rt = w.runtimes["fall"]
    ok, _ = w._face_gate(rt, time.monotonic(), object(), [])
    assert ok, "组件不可用时门控应放行，退回 P0 纯 VLM"
    w.stop(); db.close()
    passed.append("D3 人脸组件不可用 → 退回纯 VLM（不再静默不告警）")


def test_d4_threshold_from_rule():
    s, db, space = make_env()
    # 识别器/全局阈值 0.45，规则级阈值调到 0.38；sim=0.40 应判家人
    rule = fast_rule(use_face=True, face_threshold=0.38)
    face = StubFaceRecognizer([{
        "similarity": 0.40, "best_name": "妈妈",
        "per_faces": [{"similarity": 0.40, "best_name": "妈妈", "known": True}],
    }], threshold=0.45)
    w = make_worker(rule, db, space, s, face=face)
    rt = w.runtimes["fall"]
    ok, note = w._face_gate(rt, time.monotonic(), object(), [])
    assert not ok and "家人" in note, f"规则阈值 0.38 下 sim=0.40 应判家人，实际: {note}"
    w.stop(); db.close()
    passed.append("D4 人脸阈值统一取规则级 face_threshold")


def test_d5_multi_person():
    s, db, space = make_env()
    # 家人 + 陌生人同框：最像家人的脸不再是唯一判据
    rule = fast_rule(use_face=True, face_threshold=0.45)
    face = StubFaceRecognizer([{
        "similarity": 0.82, "faces": 2, "best_name": "妈妈",
        "per_faces": [
            {"similarity": 0.82, "best_name": "妈妈", "known": True},
            {"similarity": 0.18, "best_name": "", "known": False},
        ],
    }])
    w = make_worker(rule, db, space, s, face=face)
    rt = w.runtimes["fall"]
    ok, _ = w._face_gate(rt, time.monotonic(), object(), [])
    assert ok and "face" in rt.gate_notes, "同框出现陌生人时应放行"
    assert rt.gate_notes["face"]["stranger"]["similarity"] == 0.18
    w.stop()

    # 多人中只有一人倒地，也应放行（不能只评最大人框）
    s2, db2, space2 = make_env()
    rule2 = fast_rule(use_pose=True, pose_confirm_s=0.0, pose_fall_threshold=0.6)
    pose = StubPoseEstimator([[
        {"is_fall": False, "score": 0.1},
        {"is_fall": True, "score": 0.9},
    ]])
    w2 = make_worker(rule2, db2, space2, s2, pose=pose)
    rt2 = w2.runtimes["fall"]
    ok, note = w2._pose_gate(rt2, time.monotonic(), object(), [])
    assert ok, f"多人中有人倒地应放行: {note}"
    assert rt2.gate_notes["pose"]["persons"] == 2
    w2.stop(); db2.close()
    passed.append("D5 逐框评估（家人+陌生人同框 / 多人中一人倒地）")


# --------------------------------------------------------------------------- D6
def test_d6_prefetch_source_count():
    s, db, space = make_env()
    # prefetch 打开，但触发规则 pre_buffer_s=0：窗口不应把触发帧算成预取帧
    rule = fast_rule(pre_buffer_s=0.0, window_s=0.05, cooldown_s=0.0)
    w = make_worker(rule, db, space, s, prefetch=True)
    assert w.prefetch_enabled, "应启用预取线程"
    w.start()
    deadline = time.time() + 6
    while time.time() < deadline:
        if db.count_incidents() >= 1:
            break
        time.sleep(0.02)
    w.stop()
    inc = [i for i in db.list_incidents() if i.rule_id == "fall"]
    assert inc, "应产生 fall 事件"
    ev = inc[0].evidence
    assert ev.get("window_prefetch_frames", -1) == 0, (
        f"pre_buffer_s=0 时预取帧数应为 0，实际 {ev}"
    )
    assert ev.get("window_main_frames", 0) >= 1 and "vlm_elapsed_s" in ev
    db.close()
    passed.append("D6 预取帧按来源统计（不再假阳性满足验收）")


# --------------------------------------------------------------------------- D7/D8
def test_d7_d8_vlm_failure_and_cooldown():
    s, db, space = make_env(vlm_error_retry_s=1.0)
    rule = fast_rule(cooldown_s=30.0)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["fall"]
    now = time.monotonic()

    w._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error="Ollama 未启动"))
    assert rt.state == PipelineState.COOLDOWN
    assert rt.cooldown_until - now <= 1.2, "VLM 失败不应进入规则的长冷却"
    assert w.get_status().degraded is True and w.get_status().vlm_errors >= 1
    assert rt.vlm_errors == 1

    w._finish_vlm(rt, VlmVerdict(False, 0.2, "未命中", {}))
    assert rt.state == PipelineState.IDLE, "未命中应立即回到巡检（不冷却）"
    assert rt.cooldown_until <= time.monotonic() + 0.01
    assert w.get_status().degraded is False and rt.vlm_errors == 0, "恢复后应清除降级态"

    w._finish_vlm(rt, VlmVerdict(True, 0.9, "命中", {}))
    t_after_hit = time.monotonic()
    assert rt.state == PipelineState.COOLDOWN
    # 用调用返回后紧接着的时间点比较，避免慢机器上「调用→断言」之间的调度延迟吃掉余量
    assert rt.cooldown_until - t_after_hit >= 29.0, "只有命中才进入规则冷却"
    w.stop(); db.close()
    passed.append("D7/D8 VLM 失败短重试+降级标记；仅命中后冷却")


# --------------------------------------------------------------------------- D9
def test_d9_probe_timeout():
    probe = VideoStream.probe("rtsp://127.0.0.1:1/nonexistent", timeout_s=2.0)
    assert not probe.ok, "不可达地址应返回失败"
    assert probe.elapsed_s <= 3.5, f"探测应在硬超时内返回，实际 {probe.elapsed_s:.2f}s"
    assert probe.message, "失败原因应明确"
    passed.append(f"D9 拉流探测硬超时生效（{probe.elapsed_s:.2f}s 返回）")


# --------------------------------------------------------------------------- D10
def test_d10_single_shared_stream():
    created = []
    s, db, space = make_env(prefetch_enabled=True, prefetch_fps=8.0, prefetch_width=160)
    rule = fast_rule(pre_buffer_s=0.3)

    def factory():
        stream = SyntheticStream(fps=60)
        created.append(stream)
        return stream

    w = make_worker(rule, db, space, s, stream_factory=factory)
    assert w.prefetch_enabled and len(created) == 1, "预取与主循环只能创建一条流"
    assert w._frame_source.stream is w._stream
    assert w._frame_source.thumb_ring is w.thumb_ring
    w.start()
    try:
        ok = wait_until(lambda: w._frame_source.health()["decoded_frames"] >= 3, timeout=5.0)
        assert ok, f"取帧线程应尽快出帧，实际 {w._frame_source.health()}"
        first = w._frame_source.latest()
        second_ok = wait_until(
            lambda: (w._frame_source.latest().frame_id if w._frame_source.latest() else 0) > first.frame_id,
            timeout=3.0,
        )
        assert first and second_ok, "共享最新帧应持续前进"
        w.runtimes["fall"].state = PipelineState.VLM
        before = w._frame_source.health()["decoded_frames"]
        advanced = wait_until(lambda: w._frame_source.health()["decoded_frames"] > before, timeout=3.0)
        assert advanced, "VLM 等待期间唯一取帧线程应继续解码"
    finally:
        w.stop()
        db.close()
    passed.append("D10 单 RTSP 连接，预取与主循环共享最新帧")


# --------------------------------------------------------------------------- D11
def test_d11_token_auth():
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app

    s, db, space = make_env(api_token="secret-token", auth_enabled=True, auto_start=False)
    state = build_state(s)
    set_state(state)
    app = create_app(s)
    client = TestClient(app)
    assert client.get("/api/health").status_code == 200, "健康检查应放行（容器探活）"
    assert client.get("/api/cameras").status_code == 401, "无凭证访问受保护接口应被拒绝"
    assert client.get("/docs").status_code == 401, "API 文档应受保护"
    assert client.get("/evidence/").status_code == 404, "证据目录不应再静态挂载"
    assert client.get("/").status_code == 200, "首页静态页面应放行"
    h = client.get("/api/health", headers={"Authorization": "Bearer secret-token"})
    assert h.status_code == 200 and h.json()["stub"] is False
    assert client.get(
        "/api/cameras", headers={"Authorization": "Bearer secret-token"}
    ).status_code == 200, "服务令牌 Bearer 应可访问受保护接口"
    state.shutdown()
    set_state(None)
    db.close()
    passed.append("D11 登录鉴权（健康检查放行 / 无凭证 401 / Bearer 令牌 200）")


# --------------------------------------------------------------------------- D12
def test_d12_overrides_validation():
    assert validate_overrides({"idle_interval_s": 0.5}) == {"idle_interval_s": 0.5}
    for bad in ({"id": "other"}, {"trigger_mode": "schedule"}, {"idle_interval_s": "abc"}):
        try:
            validate_overrides(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 overrides 应被拒绝: {bad}")
    passed.append("D12 overrides 白名单 + 类型校验")


# --------------------------------------------------------------------------- D15
class _FakeResp:
    def __init__(self, status: int, text: str, data: dict | None = None):
        self.status_code = status
        self.text = text
        self._data = data or {}

    def json(self):
        return self._data


class _FakeHttp:
    def __init__(self, resp: _FakeResp):
        self.resp = resp
        self.payload: dict = {}

    def post(self, path, json=None):
        self.payload = json or {}
        return self.resp


def _vlm_frames(fake: _FakeHttp) -> int:
    return sum(
        1 for part in fake.payload["messages"][0]["content"]
        if part["type"] == "image_url"
    )


def test_d15_context_budget_and_error_body():
    schema = {"type": "object", "properties": {"is_event": {"type": "boolean"}}}
    frames = [np.zeros((16, 16, 3), dtype="uint8") for _ in range(5)]

    # 预算 (3500-400)/1100 = 2 帧，5 帧输入应被裁到 2 帧
    client = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=3500, tokens_per_image=1100, prompt_tokens=400,
    )
    assert client.max_frames == 2
    ok_resp = _FakeResp(200, "", {
        "choices": [{"message": {"content": '{"is_event": true, "confidence": 0.9, "reason": "ok"}'}}]
    })
    fake = _FakeHttp(ok_resp)
    client._client = fake
    verdict = client.analyze(frames, "判断是否摔倒", schema, confidence_threshold=0.6)
    assert _vlm_frames(fake) == 2, "超预算的帧必须被裁掉"
    assert verdict.frames_used == 2 and verdict.frames_dropped == 3
    assert verdict.is_event is True and verdict.confidence == 0.9
    # 字段名/取值约束与扁平示例都写进了 prompt（不再回显 schema 本身）
    _prompt_text = fake.payload["messages"][0]["content"][0]["text"]
    assert "字段名用英文" in _prompt_text
    assert "输出示例" in _prompt_text
    assert "value" in _prompt_text  # 明确禁止 {"type","value"} 包装

    # 400 的服务端正文必须出现在 error 里，而不是只剩 "400 Bad Request"
    err_body = json.dumps({"error": {"message": "request (8367 tokens) exceeds the available context size (8192 tokens)"}})
    client2 = VlmClient("http://x/v1", "k", "m", context_tokens=8192)
    client2._client = _FakeHttp(_FakeResp(400, err_body))
    v2 = client2.analyze(frames, "判断是否摔倒", schema)
    assert "exceeds the available context size" in v2.error, v2.error
    assert "400" in v2.error
    passed.append("D15 上下文预算裁帧 + 400 正文可观测")


# --------------------------------------------------------------------------- D16
def test_d16_pose_independent_of_detector_person():
    """通用 YOLO 没检出 person 时，姿态模型仍应独立确认倒地并触发。"""
    s, db, space = make_env()
    rule = fast_rule(use_pose=True, pose_confirm_s=0.05, pose_fall_threshold=0.6)
    detector = StubDetector([[]])
    pose = StubPoseEstimator([{"is_fall": True, "score": 0.9}])
    w = make_worker(rule, db, space, s, detector=detector, pose=pose)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()

    w._step_rule(rt, t0, object(), [], t0)
    assert rt.state == PipelineState.IDLE and pose.calls == 1, "首帧应调用姿态模型并等待持续确认"
    w._step_rule(rt, t0 + 0.06, object(), [], t0 + 0.06)
    assert rt.state == PipelineState.TRIGGERED, "通用检测无 person 时，持续倒地仍应触发"
    assert rt.gate_notes["pose"]["score"] == 0.9
    assert rt.yolo_hits == 0, "姿态独立触发不应虚增 YOLO 命中数"
    assert "通用 YOLO 未命中" in w.get_status().message
    w.stop(); db.close()
    passed.append("D16 姿态独立触发（通用 YOLO 漏检 person 不再阻断摔倒）")


# --------------------------------------------------------------------------- D17
def test_d17_skip_vlm_debug_switch():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CAMWATCH_VLM_ENABLED", None)
        assert Settings().vlm_enabled is True, "未配置时必须默认调用 VLM"

    s, db, space = make_env(vlm_enabled=False)
    rule = fast_rule(use_pose=True, pose_confirm_s=0.05, pose_fall_threshold=0.6)
    pose = StubPoseEstimator([{"is_fall": True, "score": 0.9}])
    vlm = StubVlm([{"is_event": True, "confidence": 0.9}])
    w = make_worker(rule, db, space, s, detector=StubDetector([["person"]]), pose=pose, vlm=vlm)
    rt = w.runtimes["fall"]
    t0 = time.monotonic()
    frame = np.zeros((16, 16, 3), dtype="uint8")

    w._step_rule(rt, t0, frame, [], t0)
    w._step_rule(rt, t0 + 0.06, frame, [], t0 + 0.06)
    assert rt.state == PipelineState.TRIGGERED, "关闭 VLM 不应绕过姿态门控"
    w._step_rule(rt, t0 + 0.07, frame, [], t0 + 0.07)
    w._step_rule(rt, t0 + 0.12, frame, [], t0 + 0.12)
    assert vlm.calls == 0, "调试模式不得请求 VLM"
    assert rt.vlm_future is None and rt.window == []
    assert rt.state == PipelineState.TRIGGERED, "调试模式应继续加密采样"
    assert "VLM 调试跳过" in w.get_status().message
    assert w.get_status().incidents == 0
    assert pose.calls >= 1, "关闭 VLM 前仍应执行姿态初筛"
    w.stop(); db.close()
    passed.append("D17 默认调用 VLM，关闭后仅跳过 VLM 并保留采样")


def test_d18_rule_param_bounds_and_relations():
    """D18 采样周期边界与跨字段关联校验（USER_GUIDE §6.2.1/6.2.2）。"""
    from pydantic import ValidationError

    # 5 个预设规则 + 测试常用极小值都应能构造（下限刻意很小，不拦加速值）
    for r in _default_rules():
        assert r.id  # 构造即触发校验，能到这里说明通过
    EventRule(name="tiny", idle_interval_s=0.02, active_interval_s=0.01, window_s=0.05)
    EventRule(name="sched", trigger_mode=TriggerMode.SCHEDULE, window_s=0.0, idle_interval_s=180)

    def rejects(**kw) -> bool:
        try:
            EventRule(name="x", **kw)
        except ValidationError:
            return True
        return False

    # 字段级边界：忙等根源、越界阈值/帧数
    assert rejects(idle_interval_s=0)
    assert rejects(active_interval_s=-1)
    assert rejects(confidence_threshold=1.5)
    assert rejects(vlm_max_frames=0)
    assert rejects(idle_interval_s=99999)
    # 跨字段关联
    assert rejects(active_interval_s=5, window_s=3)      # active >= window
    assert rejects(window_s=0)                            # object 模式窗口为 0
    # overrides 也走同一层校验
    assert validate_overrides({"idle_interval_s": 0.5}) == {"idle_interval_s": 0.5}
    try:
        validate_overrides({"active_interval_s": 100})
    except ValueError:
        pass
    else:
        raise AssertionError("overrides 越界应被拒绝")
    passed.append("D18 参数边界 + 跨字段关联 + overrides 校验")


# --------------------------------------------------------------------------- D19
def test_d19_nested_schema_verdict_payload():
    """兼容服务把判定值填进 Schema properties 后返回的嵌套 JSON。"""
    schema = {
        "type": "object",
        "properties": {
            "is_event": {"type": "boolean"},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["is_event", "confidence", "reason"],
    }
    nested = {
        "type": "object",
        "properties": {
            "is_event": True,
            "confidence": 0.9,
            "reason": "连续多帧显示人员平躺于地面且持续不起",
        },
    }
    frames = [np.zeros((16, 16, 3), dtype="uint8")]
    client = VlmClient("http://x/v1", "k", "m")
    client._client = _FakeHttp(_FakeResp(200, "", {
        "choices": [{"message": {"content": json.dumps(nested, ensure_ascii=False)}}]
    }))
    verdict = client.analyze(frames, "判断是否摔倒", schema, confidence_threshold=0.6)
    assert verdict.error == "" and verdict.is_event is True, verdict
    assert verdict.confidence == 0.9 and "平躺" in verdict.reason, verdict
    assert verdict.raw == nested, "证据中应保留模型原始返回，便于审计"
    passed.append("D19 嵌套 Schema 判定解析（true 不再被误读为 false）")


# --------------------------------------------------------------------------- D20
def test_d20_pose_window_anchors_and_context_trim():
    """摔倒抽样锁住起点/首次倒地/触发/尾帧，上下文裁剪也不能丢尾帧。"""
    items = [FrameItem(float(i), object()) for i in range(10)]
    picked = _pick_pose_frames(items, 4, started_ts=2.1, trigger_ts=5.0)
    assert picked == [items[i].frame for i in (0, 2, 5, 9)], picked
    assert _trim_frames(list(range(10)), 4) == [0, 3, 6, 9]
    assert _trim_frames(list(range(10)), 1) == [5]
    passed.append("D20 摔倒关键帧锚点 + 上下文裁剪保留首尾")


if __name__ == "__main__":
    test_d1_no_busy_yolo_during_vlm()
    test_d2_pose_since_reset()
    test_d3_face_none_falls_back()
    test_d4_threshold_from_rule()
    test_d5_multi_person()
    test_d6_prefetch_source_count()
    test_d7_d8_vlm_failure_and_cooldown()
    test_d9_probe_timeout()
    test_d10_single_shared_stream()
    test_d11_token_auth()
    test_d12_overrides_validation()
    test_d15_context_budget_and_error_body()
    test_d16_pose_independent_of_detector_person()
    test_d17_skip_vlm_debug_switch()
    test_d18_rule_param_bounds_and_relations()
    test_d19_nested_schema_verdict_payload()
    test_d20_pose_window_anchors_and_context_trim()
    print("PASS:", " / ".join(passed))
