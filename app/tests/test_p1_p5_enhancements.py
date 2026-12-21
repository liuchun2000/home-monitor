"""P1~P5 增强回归自测（本次 1-5 项修改）。

运行：cd app && .venv/bin/python tests/test_p1_p5_enhancements.py

覆盖：
  P1 全局队列排队超时 / 深度时序 / 趋势告警 / 排队与推理耗时拆分 / 状态接口暴露
  P2 VLM JSON 类型归一化 / 中文别名 / 数组包裹 / 契约不匹配独立错误类 / 规则契约联动
  P3 人脸独立检测通路 / 不确定带 / 跨帧投票 / ROI 多人并集
  P4 event_ts 与 created_ts 分离 / 分析延迟 / 证据帧墙钟 / 耗时拆分
  P5 per-rule 状态 / VLM 期间低频续帧 / 证据保存异步化
全部用 stub + 临时目录，不需要真实摄像头、模型或 Ollama。
"""

from __future__ import annotations

import json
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
    DEFAULT_VLM_SCHEMA, Camera, CameraRule, EventRule, PipelineState, Space,
)
from camwatch.pipeline.ring import FrameItem                # noqa: E402
from camwatch.pipeline.sampler import CameraWorker, _EvidenceSnapshot  # noqa: E402
from camwatch.streaming.synthetic import SyntheticStream     # noqa: E402
from camwatch.vision.detector import StubDetector            # noqa: E402
from camwatch.vision.face import StubFaceRecognizer          # noqa: E402
from camwatch.vision.roi import select_roi                   # noqa: E402
from camwatch.vision.vlm import (                            # noqa: E402
    StubVlm, VlmClient, VlmVerdict, _extract_json, _find_verdict_object,
    validate_response_contract,
)
from camwatch.vision.vlm_executor import GlobalVlmExecutor   # noqa: E402

passed: list[str] = []


class FakeStream:
    is_opened = False
    health: dict = {}

    def close(self): pass
    def open(self): return True
    def read(self, latest=False): return None


def make_env(**kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-p15-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
                 stream_buffer_s=0.0, **kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space


def fast_rule(rid="stranger", **kw) -> EventRule:
    base = dict(
        id=rid, name=rid, trigger_classes=["person"], object_min_confidence=0.3,
        idle_interval_s=0.02, active_interval_s=0.01, pre_buffer_s=0.0,
        window_s=0.05, vlm_max_frames=3, cooldown_s=0.0,
        confidence_threshold=0.5, save_evidence=False,
    )
    base.update(kw)
    return EventRule(**base)


def make_worker(rule, db, space, s, *, detector=None, vlm=None, face=None, rules=None):
    rules = rules or [rule]
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=r.id) for r in rules])
    db.save_camera(cam)
    return CameraWorker(
        cam, rules, s, db,
        detector or StubDetector([["person"]]),
        vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}]),
        stream_factory=lambda: FakeStream(), face=face,
    )


# --------------------------------------------------------------------------- P1
def test_p1_queue_timeout_and_trend():
    gate = threading.Event()

    class BlockVlm:
        def __init__(self):
            self.n = 0
            self.lock = threading.Lock()

        def analyze(self, frames, prompt, schema, **kw):
            with self.lock:
                self.n += 1
                n = self.n
            if n == 1:
                time.sleep(0.10)   # 第一个快速完成，占 0.1s 的在途窗口
                return VlmVerdict(True, 0.9, "ok", {}, elapsed_s=0.10)
            gate.wait(2.0)         # 后续请求阻塞，制造排队
            return VlmVerdict(True, 0.9, "ok", {}, elapsed_s=0.01)

    ex = GlobalVlmExecutor(
        BlockVlm(), enabled=True, max_concurrency=1, queue_max=3,
        wait_timeout_s=0.25, backlog_streak=2,
    )
    results: dict[int, VlmVerdict] = {}
    lock = threading.Lock()

    def call(i):
        v = ex.analyze([i], "p", {})
        with lock:
            results[i] = v

    ts = [threading.Thread(target=call, args=(i,)) for i in range(3)]
    for t in ts: t.start()
    time.sleep(0.5)          # 让排队任务撞上 wait_timeout
    stats_mid = ex.stats()
    gate.set()
    for t in ts: t.join()
    st = ex.stats()

    assert any(v.error_class == "queue_timeout" for v in results.values()), \
        f"排队应有 wait_timeout 失败: {[(k, v.error_class) for k, v in results.items()]}"
    assert st["wait_timeouts"] >= 1 and stats_mid["wait_timeout_s"] == 0.25
    assert st["depth_history"], "应有队列深度时序"
    assert st["depth_trend"] in ("rising", "falling", "flat")
    assert isinstance(st["backlog_alert"], bool) and st["backlog_streak_needed"] == 2
    ok = [v for v in results.values() if not v.error]
    assert ok and any(v.inference_s > 0 for v in ok), "成功结果应带推理耗时"
    assert all(v.elapsed_s >= v.queue_wait_s for v in ok)
    ex.close()

    # 单独的排队耗时场景：4 个短任务走并发 1，后提交的必然排队
    class QuickVlm:
        def analyze(self, frames, prompt, schema, **kw):
            time.sleep(0.05)
            return VlmVerdict(True, 0.9, "ok", {}, elapsed_s=0.05)

    ex2 = GlobalVlmExecutor(QuickVlm(), enabled=True, max_concurrency=1, queue_max=8)
    out: list[VlmVerdict] = []
    lock2 = threading.Lock()

    def call2(i):
        v = ex2.analyze([i], "p", {})
        with lock2:
            out.append(v)

    ts2 = [threading.Thread(target=call2, args=(i,)) for i in range(4)]
    for t in ts2: t.start()
    for t in ts2: t.join()
    assert len(out) == 4 and any(v.queue_wait_s > 0 for v in out), \
        f"排队任务应带 queue_wait_s: {[v.queue_wait_s for v in out]}"
    assert all(v.inference_s > 0 and v.elapsed_s >= v.queue_wait_s for v in out)
    ex2.close()
    passed.append("P1 排队等待超时 + 深度时序/趋势 + 排队/推理耗时拆分")


# --------------------------------------------------------------------------- P2
class _Resp:
    status_code = 200
    text = ""

    def __init__(self, body): self.body = body
    def json(self): return self.body


class _Http:
    def __init__(self, content): self.content = content
    def post(self, *a, **kw):
        return _Resp({"choices": [{"message": {"content": self.content}}]})


def _client(content: str) -> VlmClient:
    c = VlmClient("http://fake", "k", "m")
    c._client = _Http(content)
    return c


def test_p2_json_contract():
    frame = np.zeros((16, 16, 3), dtype="uint8")
    cases = [
        ('字符串布尔', '{"is_event":"true","confidence":"0.9","reason":"x"}', True, 0.9),
        ('中文字段', '{"是否摔倒":true,"置信度":0.9}', True, 0.9),
        ('数组包裹', '{"results":[{"is_event":true,"confidence":0.9}]}', True, 0.9),
        ('markdown', '前言\n```json\n{"is_event":true,"confidence":0.9}\n```\n后记', True, 0.9),
        ('两个对象', '{"说明":"x"} {"is_event":true,"confidence":0.9}', True, 0.9),
        ('百分号置信', '{"is_event":1,"confidence":"85%"}', True, 0.85),
    ]
    for name, text, hit, conf in cases:
        v = _client(text).analyze([frame], "p", DEFAULT_VLM_SCHEMA, confidence_threshold=0.6)
        assert v.is_event is hit and abs(v.confidence - conf) < 1e-6, f"{name}: {v}"
        assert v.contract_ok and not v.error, f"{name} 契约不应失败: {v.error}"
    bad = _client('{"is_fall":true,"confidence":0.9,"reason":"x"}').analyze(
        [frame], "p", DEFAULT_VLM_SCHEMA
    )
    assert bad.error_class == "contract_mismatch" and bad.contract_ok is False
    assert not bad.retryable, "契约不匹配是确定性错误，不该重试"
    assert "缺少判定字段" in bad.error
    # 原始返回保留（D19 语义不回退）
    nested = {"type": "object", "properties": {"is_event": True, "confidence": 0.9}}
    assert _extract_json(json.dumps(nested)) == nested
    assert _find_verdict_object(nested, "is_event")["is_event"] is True
    assert validate_response_contract(
        {"is_event": True, "confidence": 0.9}, DEFAULT_VLM_SCHEMA,
        verdict_key="is_event", confidence_key="confidence",
    ) == [], "允许省略解释性 reason"
    passed.append("P2 JSON 归一化/别名/数组/契约不匹配独立分类/原始返回保留")


def test_p2_rule_contract_validator():
    try:
        EventRule(name="x", verdict_key="is_fall")
        raise AssertionError("判定字段不在 Schema 中应被拒绝")
    except ValueError as exc:
        assert "不在 vlm_schema.properties" in str(exc)
    assert EventRule(name="x", verdict_value="true").verdict_value is True
    assert EventRule(name="x", verdict_value="0").verdict_value is False
    passed.append("P2 规则级 VLM 契约联动校验 + verdict_value 归一")


# --------------------------------------------------------------------------- P3
def test_p3_face_independent_vote_and_band():
    s, db, space = make_env(face_vote_frames=2, face_unknown_band=0.20,
                            face_vote_window_s=5.0)
    rule = fast_rule(use_face=True, face_threshold=0.45)
    face = StubFaceRecognizer([{"known": False, "similarity": 0.18, "best_name": "我1"}])
    w = make_worker(rule, db, space, s, face=face)
    rt = w.runtimes["stranger"]
    frame = np.zeros((64, 64, 3), dtype="uint8")
    # YOLO 完全无命中：人脸独立通路仍应被调用
    w._step_rule(rt, 1.0, frame, [], 1.0)
    assert face.calls >= 1, "人脸门控不应依赖 YOLO person 框"
    assert rt.state == PipelineState.IDLE, "第一票不该放行"
    assert len(rt.face_votes) == 1
    w._step_rule(rt, 1.02, frame, [], 1.02)
    assert rt.state == PipelineState.TRIGGERED, "第二票应放行"
    assert rt.gate_notes["face"]["vote_frames"] == 2

    # 不确定带：0.30 落在 [0.25, 0.45)，人脸不下结论，放行给 VLM 结合参考照仲裁
    s2, db2, space2 = make_env(face_vote_frames=2, face_unknown_band=0.20)
    face2 = StubFaceRecognizer([{"known": False, "similarity": 0.30, "best_name": "我1"}])
    w2 = make_worker(rule, db2, space2, s2, face=face2)
    rt2 = w2.runtimes["stranger"]
    used_t = 0.0
    for i in range(3):
        used_t = 2.0 + i * 0.02
        w2._step_rule(rt2, used_t, frame, [], used_t)
        if rt2.state != PipelineState.IDLE:
            break
    assert rt2.state == PipelineState.TRIGGERED, "不确定带应放行进入 VLM 窗口，由 VLM 仲裁身份"
    assert rt2.face_decision == "uncertain", "不确定带不应被当陌生人确认"
    assert rt2.face_votes == [], "不确定带不应累计陌生人票"
    assert rt2.gate_notes["face"]["_decision"] == "uncertain"
    db.close(); db2.close()
    passed.append("P3 人脸独立通路 + 不确定带放行 VLM 仲裁 + 跨帧投票")


def test_p3_skip_frame_keeps_stranger_votes():
    """skip（未检出/过小脸）帧不得清空已投陌生人票，否则走得快即可规避检测。

    回归现场问题：14:21:54 单帧判陌生人投 1 票，其后多帧"未检出人脸/脸过小"
    把票洗成 0，face_vote_frames=2 永远凑不够 → 检不出陌生人事件。
    """
    s, db, space = make_env(face_vote_frames=2, face_vote_window_s=8.0)
    rule = fast_rule(use_face=True, face_threshold=0.45)
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["stranger"]

    # 第1帧：明确陌生人 → 投第1票
    rt.face_decision = "stranger"
    voted, _ = w._face_vote_step(rt, 1.0, True)
    assert not voted and len(rt.face_votes) == 1, "第1票不应放行，应留存1票"

    # 第2帧：skip（背对/低头/脸过小），passed=False → 票必须保留
    rt.face_decision = "skip"
    voted, _ = w._face_vote_step(rt, 2.0, False)
    assert not voted and len(rt.face_votes) == 1, "skip 帧不应清空已投陌生人票"

    # 连续多帧 skip 仍不清票（模拟走得快、中间多帧看不到脸）
    for t in (3.0, 4.0, 5.0):
        rt.face_decision = "skip"
        w._face_vote_step(rt, t, False)
    assert len(rt.face_votes) == 1, "连续 skip 帧仍应保留票"

    # 再一帧明确陌生人 → 第2票，跨帧确认放行
    rt.face_decision = "stranger"
    voted, _ = w._face_vote_step(rt, 6.0, True)
    assert voted, "skip 帧保留票后，第2张陌生人票应放行"
    assert rt.face_votes == [], "放行后票应清空"

    # known 帧（明确家人）必须清票——这是唯一合法的作废条件
    rt.face_decision = "stranger"; w._face_vote_step(rt, 7.0, True)
    rt.face_decision = "known"; w._face_vote_step(rt, 7.5, False)
    assert rt.face_votes == [], "家人出现应清空票"

    # 窗口过期：8s 窗口外的旧票应被淘汰
    rt.face_decision = "stranger"; w._face_vote_step(rt, 20.0, True)
    rt.face_decision = "skip"; w._face_vote_step(rt, 29.0, False)
    assert rt.face_votes == [], "skip 帧也应淘汰窗口外旧票"

    db.close()
    passed.append("P3 skip 帧不清票（走得快无法规避）+ known 清票 + 窗口过期")


def test_p3_degenerate_single_effective_frame_when_no_anchor():
    """无法建锚时（轨迹开但脸太小）单张有效陌生人帧即确认；能建锚/轨迹关时保持多票。"""
    s, db, space = make_env(face_vote_frames=2, face_vote_window_s=8.0,
                            track_enabled=True, track_anchor_min_px=96.0)
    rule = fast_rule(use_face=True, face_threshold=0.45)
    w = make_worker(rule, db, space, s)

    def one_vote(worker, face_px, track_on):
        worker.track_enabled = track_on
        rt = worker.runtimes["stranger"]
        rt.face_votes = []
        rt.face_decision = "stranger"
        rt.gate_notes = {"face": {"stranger": {"similarity": 0.12, "face_px": face_px}}}
        return worker._face_vote_step(rt, 1.0, True)

    # 轨迹开 + 脸 26px < 建锚 96px → 无法建锚，退化单票放行
    voted, _ = one_vote(w, 26.0, True)
    assert voted, "无法建锚时单张有效帧应即确认"
    # 轨迹开 + 脸 150px >= 96 → 能建锚，保持 2 票，单票不放行
    voted, _ = one_vote(w, 150.0, True)
    assert not voted, "能建锚时应保持多票门槛"
    # 轨迹关 + 脸 26px → 保持原多票语义，不退化
    voted, _ = one_vote(w, 26.0, False)
    assert not voted, "轨迹关闭时不应退化，仍按 face_vote_frames"
    # 取不到质量信号 → 保持多票，不退化
    w.track_enabled = True
    rt = w.runtimes["stranger"]
    rt.face_votes = []
    rt.face_decision = "stranger"
    rt.gate_notes = {"face": {"stranger": {"similarity": 0.12}}}
    voted, _ = w._face_vote_step(rt, 1.0, True)
    assert not voted, "无 face_px 信号时不应退化"

    db.close()
    passed.append("P3 无法建锚退化单帧确认 + 能建锚/轨迹关保持多票")


def test_p3_roi_union():
    frame = np.zeros((360, 640, 3), dtype="uint8")
    a, b = (10, 10, 40, 80), (100, 100, 140, 180)
    box, info = select_roi([a, b], frame.shape, min_gain_ratio=0.5)
    assert box is not None and info.get("boxes_merged") == 2
    assert box[0] <= a[0] and box[2] >= b[2], "ROI 应覆盖所有人的框"
    passed.append("P3 ROI 多人并集（不再只放大最大人框）")


# --------------------------------------------------------------------------- P4
def test_p4_event_time_and_async_evidence():
    s, db, space = make_env()
    rule = fast_rule(save_evidence=True)
    frame = np.zeros((24, 32, 3), dtype="uint8")
    w = make_worker(rule, db, space, s)
    rt = w.runtimes["stranger"]
    rt.window = [FrameItem(time.monotonic() - 3.0, frame)]
    rt.trigger_ts = rt.window[0].ts
    rt.vlm_elapsed_s = 1.2
    rt.vlm_queue_wait_s = 0.4
    rt.vlm_inference_s = 0.8
    verdict = VlmVerdict(True, 0.9, "命中", {}, elapsed_s=1.2,
                         queue_wait_s=0.4, inference_s=0.8)
    inc = w._emit(rt, verdict, "stranger", "high", "测试事件")
    assert inc.event_ts and inc.created_ts and inc.ts == inc.event_ts
    ev = inc.evidence
    assert ev["event_ts"] == inc.event_ts and ev["created_ts"] == inc.created_ts
    assert ev["analysis_delay_s"] >= 2.0, f"应反映 3s 前的事发时刻: {ev['analysis_delay_s']}"
    assert ev["vlm_queue_wait_s"] == 0.4 and ev["vlm_inference_s"] == 0.8
    # P5：证据保存异步，稍后回填 frame_path 与选帧依据（含可读墙钟）
    deadline = time.time() + 3
    saved = db.get_incident(inc.id)
    while time.time() < deadline and not saved.frame_path:
        time.sleep(0.02)
        saved = db.get_incident(inc.id)
    assert saved.frame_path, "后台证据任务应回填 frame_path"
    assert Path(saved.frame_path).exists()
    meta = saved.evidence.get("evidence_frame") or {}
    assert meta.get("strategy") and "frame_wall_ts" in meta
    w.stop(); db.close()
    passed.append("P4 事发/落库时间分离 + 耗时拆分；P5 证据异步回填")


# --------------------------------------------------------------------------- P5
def test_p5_per_rule_status_and_keepalive():
    s, db, space = make_env(vlm_keepalive_interval_s=0.05)
    r1, r2 = fast_rule("stranger"), fast_rule("fall")
    w = make_worker(r1, db, space, s, rules=[r1, r2])
    w._set_rule_state(w.runtimes["stranger"], PipelineState.VLM, "陌生人送 VLM")
    w._set_rule_state(w.runtimes["fall"], PipelineState.VLM, "摔倒送 VLM")
    st = w.get_status()
    assert len(st.rules) == 2, "per-rule 状态数组应保留两条 VLM 状态"
    assert {x["state"] for x in st.rules} == {"vlm"}
    assert st.active_rule == "fall", "单值字段保留兼容"
    assert w._next_due(time.monotonic()) is None, "D1 语义不变"

    # 让帧源真正发布帧，再验证低频续帧（不跑 YOLO、不计采样数）
    w._frame_source.stream = SyntheticStream(fps=60)
    w._frame_source.start()
    deadline = time.time() + 2
    while time.time() < deadline and w._frame_source.latest() is None:
        time.sleep(0.01)
    before = (len(w.ring.items()) if hasattr(w.ring, "items") else len(w.ring.window(0, 1e12)),
              w.get_status().samples_total)
    w._keepalive_frame(time.monotonic())
    after = (len(w.ring.items()) if hasattr(w.ring, "items") else len(w.ring.window(0, 1e12)),
             w.get_status().samples_total)
    assert after[0] > before[0], "VLM 期间应低频把帧放进 ring"
    assert after[1] == before[1], "续帧不该计入 samples_total"
    w.stop(); db.close()
    passed.append("P5 per-rule 状态 + VLM 期间低频续帧（不跑 YOLO）")


if __name__ == "__main__":
    test_p1_queue_timeout_and_trend()
    test_p2_json_contract()
    test_p2_rule_contract_validator()
    test_p3_face_independent_vote_and_band()
    test_p3_roi_union()
    test_p4_event_time_and_async_evidence()
    test_p5_per_rule_status_and_keepalive()
    print("PASS:", " / ".join(passed))
