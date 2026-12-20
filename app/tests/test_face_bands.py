"""人脸三档分区 + 参考照 + 以人脸为准（face_authoritative）回归自测。

运行：cd app && .venv/bin/python tests/test_face_bands.py

覆盖：
  A 明确陌生人区：prompt 注入"人脸已判定陌生人"、去掉行为反推身份误导句、不附参考照；
    VLM 以"家庭成员"理由判未命中时，按人脸结论兜底为命中事件并保留原判审计。
  B 不确定带：附 top1-2 家人参考照（按 similarity 排序），VLM 结合参考照仲裁；
    无参考照时至少清理误导句再送 VLM；VLM 客户端把参考照排在监控帧之前并共用帧预算。
  C face_authoritative=True：陌生人区直接告警不调用 VLM；不确定/家人均不告警；
    人脸组件不可用时自动退回 VLM（D3）。
  D 家人库保留逐张照片向量：gallery 结构 + 按 similarity 取 top-K 参考照（非按均值排序）。
  E rule_specs 预置陌生人 prompt 不再包含误导句，运行期清洗幂等。
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                              # noqa: E402
from camwatch.db import Database                                 # noqa: E402
from camwatch.models import (                                    # noqa: E402
    DEFAULT_VLM_SCHEMA, Camera, CameraRule, EventRule, PipelineState, Space,
)
from camwatch.pipeline.ring import FrameItem                     # noqa: E402
from camwatch.pipeline.sampler import CameraWorker               # noqa: E402
from camwatch.rule_specs import (                                # noqa: E402
    PRESET_RULES, STRANGER_MISLEADING_SENTENCE, preset_prompt, strip_stranger_misleading,
)
from camwatch.vision.detector import StubDetector                # noqa: E402
from camwatch.vision.face import (                               # noqa: E402
    InsightFaceRecognizer, StubFaceRecognizer,
)
from camwatch.vision.vlm import StubVlm, VlmClient               # noqa: E402

passed: list[str] = []


class FakeStream:
    is_opened = False
    health: dict = {}

    def close(self): pass
    def open(self): return True
    def read(self, latest=False): return None


class FakeDet:
    def __init__(self, cls="person", conf=0.9, bbox=(0.0, 0.0, 20.0, 40.0)):
        self.class_name = cls
        self.confidence = conf
        self.bbox = bbox


def make_env(**settings_kw):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-bands-"))
    s = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
                 stream_buffer_s=0.0, **settings_kw)
    db = Database(s.db_path)
    space = Space(name="客厅")
    db.save_space(space)
    return s, db, space, tmp


def fast_rule(rid="stranger", **kw) -> EventRule:
    base = dict(
        id=rid, name=rid, trigger_classes=["person"], object_min_confidence=0.3,
        idle_interval_s=0.02, active_interval_s=0.01, pre_buffer_s=0.0,
        window_s=0.05, vlm_max_frames=3, cooldown_s=0.0, confidence_threshold=0.5,
        save_evidence=False, use_face=True, face_threshold=0.45,
    )
    base.update(kw)
    return EventRule(**base)


def make_worker(rule, s, db, space, *, face=None, vlm=None):
    cam = Camera(name="cam", space_id=space.id, rules=[CameraRule(rule_id=rule.id)])
    db.save_camera(cam)
    vlm = vlm or StubVlm([{"is_event": True, "confidence": 0.9, "reason": "自测"}])
    w = CameraWorker(
        cam, [rule], s, db, StubDetector([["person"]]), vlm,
        stream_factory=lambda: FakeStream(), face=face,
    )
    return w, vlm


def drive_vlm(w, rt, frame):
    """走人脸门控 → 跨帧投票 → 提交 VLM → 完成回调，返回 VLM 原始 verdict。"""
    passed, note = w._face_gate(rt, 1.0, frame, [])
    assert passed, f"人脸门控应放行: {note}"
    if w.face is not None:
        voted, vote_note = w._face_vote_step(rt, 1.0, passed)
        assert voted, f"人脸投票应放行: {vote_note}"
    rt.window = [FrameItem(1.0, frame)]
    rt.trigger_ts = 1.0
    w._submit_vlm(rt)
    verdict = rt.vlm_future.result(timeout=5)
    w._poll_vlm(time.monotonic())
    return verdict


# --------------------------------------------------------------------------- A
def test_confirmed_zone_prompt_and_override():
    s, db, space, _ = make_env(face_unknown_band=0.24, face_vote_frames=1)
    rule = fast_rule()
    face = StubFaceRecognizer([{"known": False, "similarity": 0.0, "best_name": "llj"}])
    vlm = StubVlm([{
        "is_event": False, "confidence": 0.9,
        "reason": "画面中始终为同一家庭成员在室内活动，无陌生人相关行为",
    }])
    w, vlm = make_worker(rule, s, db, space, face=face, vlm=vlm)
    rt = w.runtimes["stranger"]
    frame = np.zeros((32, 32, 3), dtype="uint8")
    drive_vlm(w, rt, frame)

    prompt = vlm.prompts_seen[0]
    assert "【前置人脸比对已判定此人为陌生人】" in prompt, f"应注入明确陌生人结论: {prompt[:200]}"
    assert "相似度 0.00" in prompt, prompt
    assert "0.21" in prompt, f"应写明陌生人确认线 0.45-0.24=0.21: {prompt[:200]}"
    assert "不要重新判断身份" in prompt
    assert STRANGER_MISLEADING_SENTENCE not in prompt, "误导句必须已清理"
    assert vlm.reference_frames_seen[0] == [], "明确陌生人区不附参考照"

    incs = db.list_incidents()
    assert len(incs) == 1, f"明确陌生人区 VLM 未命中应被兜底为事件: {len(incs)} 条"
    inc = incs[0]
    assert "以人脸结论为准" in inc.detail, inc.detail
    assert inc.evidence["confidence"] == 0.9, "原始 VLM 置信度保留供审计"
    gates = inc.evidence["gates"]
    assert gates.get("_face_vlm_override") is True
    assert gates["face"]["_decision"] == "stranger"
    assert gates["_face_vlm_agreement"] == "一致"
    ov = inc.evidence["verdict"]["face_override"]
    assert ov["vlm_is_event"] is False and "家庭成员" in ov["vlm_reason"]
    w.stop(); db.close()
    passed.append("A 明确陌生人区：prompt 注入身份结论 + 清误导句 + VLM 未命中按人脸兜底")


# --------------------------------------------------------------------------- B
def test_uncertain_band_with_reference_photos():
    s, db, space, tmp = make_env(face_unknown_band=0.24, face_vote_frames=2)
    import cv2
    paths = []
    for i in range(3):
        p = tmp / f"ref{i + 1}.jpg"
        assert cv2.imwrite(str(p), np.full((16, 16, 3), 80 + i * 40, dtype="uint8"))
        paths.append(str(p))
    face = StubFaceRecognizer([{
        "known": False, "similarity": 0.30, "best_name": "我1",
        "reference_photos": [
            {"name": "我1", "similarity": 0.30, "path": paths[0]},
            {"name": "我1", "similarity": 0.28, "path": paths[1]},
            {"name": "爸爸", "similarity": 0.10, "path": paths[2]},
        ],
    }])
    rule = fast_rule()
    vlm = StubVlm([{"is_event": False, "confidence": 0.85, "reason": "与参考照是同一人"}])
    w, vlm = make_worker(rule, s, db, space, face=face, vlm=vlm)
    rt = w.runtimes["stranger"]
    frame = np.zeros((32, 32, 3), dtype="uint8")
    drive_vlm(w, rt, frame)

    prompt = vlm.prompts_seen[0]
    assert "【前置人脸比对结果不确定】" in prompt, prompt[:200]
    assert "不确定带 [0.21, 0.45)" in prompt, prompt[:240]
    assert "我1 sim=0.30" in prompt and "我1 sim=0.28" in prompt, prompt[:300]
    assert "爸爸" not in prompt, "只应带 top1-2 参考照（第 3 张被截断）"
    assert STRANGER_MISLEADING_SENTENCE not in prompt
    refs = vlm.reference_frames_seen[0]
    assert len(refs) == 2, f"应附 top1-2 参考照，实际 {len(refs)}"
    assert all(getattr(r, "shape", None) == (16, 16, 3) for r in refs)
    assert len(vlm.frames_seen[0]) == 1, "监控帧仍应送检"
    assert len(db.list_incidents()) == 0, "不确定带由 VLM 判未命中 → 不告警（无兜底覆盖）"
    assert rt.state == PipelineState.IDLE
    w.stop(); db.close()

    # 同一不确定带，VLM 判命中 → 正常产出陌生人事件
    s2, db2, space2, _ = make_env(face_unknown_band=0.24, face_vote_frames=2)
    face2 = StubFaceRecognizer([{
        "known": False, "similarity": 0.30, "best_name": "我1",
        "reference_photos": [{"name": "我1", "similarity": 0.30, "path": paths[0]}],
    }])
    vlm2 = StubVlm([{"is_event": True, "confidence": 0.8, "reason": "与参考照明显不是同一人"}])
    w2, vlm2 = make_worker(fast_rule(), s2, db2, space2, face=face2, vlm=vlm2)
    drive_vlm(w2, w2.runtimes["stranger"], np.zeros((32, 32, 3), dtype="uint8"))
    incs2 = db2.list_incidents()
    assert len(incs2) == 1 and "不是同一人" in incs2[0].detail
    assert "_face_vlm_override" not in incs2[0].evidence["gates"]
    w2.stop(); db2.close()
    passed.append("B 不确定带：top1-2 参考照 + 比对指令，VLM 正常仲裁命中/未命中")


def test_uncertain_band_without_reference_photos():
    s, db, space, _ = make_env(face_unknown_band=0.24, face_vote_frames=2)
    rule = fast_rule()
    face = StubFaceRecognizer([{"known": False, "similarity": 0.30, "best_name": "我1"}])
    vlm = StubVlm([{"is_event": False, "confidence": 0.8, "reason": "不像陌生人"}])
    w, vlm = make_worker(rule, s, db, space, face=face, vlm=vlm)
    drive_vlm(w, w.runtimes["stranger"], np.zeros((32, 32, 3), dtype="uint8"))
    prompt = vlm.prompts_seen[0]
    assert "【前置人脸比对结果不确定】" not in prompt, "没有参考照时不声明'随附 0 张'"
    assert STRANGER_MISLEADING_SENTENCE not in prompt, "至少清掉行为反推身份的误导句"
    assert vlm.reference_frames_seen[0] == []
    w.stop(); db.close()
    passed.append("B2 不确定带无可用参考照：清理误导句后按原 prompt 送 VLM")


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, content: str):
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class _CaptureHttp:
    def __init__(self, content: str):
        self._content = content
        self.payload = None

    def post(self, *args, **kwargs):
        self.payload = kwargs.get("json")
        return _Resp(self._content)


def test_vlm_client_reference_frames_before_monitor_frames():
    c = VlmClient("http://fake", "k", "m", context_tokens=3000,
                  tokens_per_image=1000, prompt_tokens=0)
    assert c.max_frames == 2, f"(3000 − 输出预留 512) // 1000 = 2，实际 {c.max_frames}"
    http = _CaptureHttp('{"is_event":false,"confidence":0.8,"reason":"ok"}')
    c._client = http
    frames = [np.zeros((8, 8, 3), dtype="uint8") for _ in range(3)]
    refs = [np.full((8, 8, 3), 100, dtype="uint8"), np.full((8, 8, 3), 200, dtype="uint8")]
    v = c.analyze(frames, "p", DEFAULT_VLM_SCHEMA, reference_frames=refs)
    assert not v.error, v.error
    content = http.payload["messages"][0]["content"]
    images = [blk for blk in content if blk.get("type") == "image_url"]
    texts = [blk.get("text", "") for blk in content if blk.get("type") == "text"]
    assert len(images) == 3, f"2 张参考照 + 1 帧监控（max_frames=2 扣除 2 张后保底 1 帧），实际 {len(images)}"
    assert any("家人库参考照片（共 2 张" in t for t in texts)
    assert any("连续帧（共 1 帧）" in t for t in texts)
    # 参考照块必须排在监控帧块之前
    ref_idx = next(i for i, b in enumerate(content) if "家人参考照 1/2" in str(b.get("text", "")))
    frame_idx = next(i for i, b in enumerate(content) if "帧 1/1" in str(b.get("text", "")))
    assert ref_idx < frame_idx
    passed.append("B3 VlmClient：参考照排在监控帧之前且共用上下文帧预算")


# --------------------------------------------------------------------------- C
def test_face_authoritative_no_vlm():
    frame = np.zeros((32, 32, 3), dtype="uint8")
    det = FakeDet()
    # 陌生人区 → 不调用 VLM，直接告警
    s, db, space, _ = make_env(face_unknown_band=0.24, face_vote_frames=1)
    rule = fast_rule(face_authoritative=True)
    face = StubFaceRecognizer([{"known": False, "similarity": 0.05, "best_name": "llj"}])
    w, vlm = make_worker(rule, s, db, space, face=face)
    rt = w.runtimes["stranger"]
    w._step_rule(rt, 1.0, frame, [det], 1.0)
    assert vlm.calls == 0, f"以人脸为准不应调用 VLM，实际 {vlm.calls} 次"
    incs = db.list_incidents()
    assert len(incs) == 1, f"人脸确认陌生人应直接告警: {len(incs)} 条"
    assert "以人脸为准" in incs[0].detail and "未调用 VLM" in incs[0].detail
    assert incs[0].evidence["gates"]["face"]["_decision"] == "stranger"
    assert incs[0].evidence["gates"]["_face_vlm_agreement"] == "人脸为准（未调用 VLM）"
    assert rt.state == PipelineState.COOLDOWN
    w.stop(); db.close()

    # 不确定带 → 以人脸为准：不告警、不调用 VLM
    s2, db2, space2, _ = make_env(face_unknown_band=0.24, face_vote_frames=1)
    face2 = StubFaceRecognizer([{"known": False, "similarity": 0.30, "best_name": "我1"}])
    w2, vlm2 = make_worker(fast_rule(face_authoritative=True), s2, db2, space2, face=face2)
    rt2 = w2.runtimes["stranger"]
    w2._step_rule(rt2, 1.0, frame, [det], 1.0)
    assert rt2.state == PipelineState.IDLE, "不确定带以人脸为准不应触发"
    assert len(db2.list_incidents()) == 0 and vlm2.calls == 0
    assert rt2.face_decision == "uncertain"
    w2.stop(); db2.close()

    # 家人 → 不告警、不调用 VLM
    s3, db3, space3, _ = make_env(face_unknown_band=0.24, face_vote_frames=1)
    face3 = StubFaceRecognizer([{"known": True, "similarity": 0.82, "best_name": "妈妈"}])
    w3, vlm3 = make_worker(fast_rule(face_authoritative=True), s3, db3, space3, face=face3)
    w3._step_rule(w3.runtimes["stranger"], 1.0, frame, [det], 1.0)
    assert len(db3.list_incidents()) == 0 and vlm3.calls == 0
    w3.stop(); db3.close()

    # 人脸组件不可用 → 自动退回 VLM（仍进入触发流程，不直接告警）
    s4, db4, space4, _ = make_env(face_unknown_band=0.24, face_vote_frames=1)
    w4, vlm4 = make_worker(fast_rule(face_authoritative=True), s4, db4, space4, face=None)
    rt4 = w4.runtimes["stranger"]
    w4._step_rule(rt4, 1.0, frame, [det], 1.0)
    assert rt4.state == PipelineState.TRIGGERED, "人脸组件缺失应退回正常 VLM 流程"
    assert len(db4.list_incidents()) == 0 and vlm4.calls == 0
    w4.stop(); db4.close()
    passed.append("C face_authoritative：陌生人直接告警/不确定与家人不告警/组件缺失退回 VLM")


# --------------------------------------------------------------------------- D
class _FakeFace:
    def __init__(self, emb, bbox=(0.0, 0.0, 40.0, 40.0), det_score=0.9):
        self.normed_embedding = np.asarray(emb, dtype="float32")
        self.bbox = np.asarray(bbox, dtype="float32")
        self.det_score = det_score


class _FakeFaceApp:
    def __init__(self, face):
        self.face = face

    def get(self, img, **kwargs):
        return [self.face]


def test_gallery_photo_topk():
    # 直接构造 gallery（结构与 reload_gallery 一致），验证逐张照片排序取 top-K
    r = object.__new__(InsightFaceRecognizer)
    r.threshold = 0.45
    r.min_face_px = 10
    r.det_threshold = 0.1
    r.use_roi = False
    r.roi_face_boost = False
    r._lock = threading.Lock()
    r._load_error = ""
    a1 = np.array([0.90, 0.43589, 0.0], dtype="float32")
    a2 = np.array([0.0, 0.0, 1.0], dtype="float32")
    b1 = np.array([0.97, 0.2431, 0.0], dtype="float32")
    b2 = np.array([0.0, 1.0, 0.0], dtype="float32")
    a_mean = (a1 + a2) / np.linalg.norm(a1 + a2)
    b_mean = (b1 + b2) / np.linalg.norm(b1 + b2)
    r._gallery = {
        "A": {"mean": a_mean, "photos": [
            {"path": "/a/a1.jpg", "emb": a1, "det_score": 0.9},
            {"path": "/a/a2.jpg", "emb": a2, "det_score": 0.9},
        ]},
        "B": {"mean": b_mean, "photos": [
            {"path": "/b/b1.jpg", "emb": b1, "det_score": 0.9},
            {"path": "/b/b2.jpg", "emb": b2, "det_score": 0.9},
        ]},
    }
    query = np.array([1.0, 0.0, 0.0], dtype="float32")
    r._ensure_app = lambda: _FakeFaceApp(_FakeFace(query))
    frame = np.zeros((64, 64, 3), dtype="uint8")
    fa = r.recognize(frame, threshold=0.45, reference_top_k=2)
    assert fa.best_name == "A", f"身份判定仍应使用均值向量（A 均值更近）: {fa.best_name}"
    refs = fa.reference_photos
    assert [x["name"] for x in refs] == ["B", "A"], f"参考照应按逐张相似度取 top2: {refs}"
    assert refs[0]["path"] == "/b/b1.jpg" and refs[1]["path"] == "/a/a1.jpg", refs
    assert abs(refs[0]["similarity"] - 0.97) < 1e-3
    assert abs(refs[1]["similarity"] - 0.90) < 1e-3
    assert r.recognize(frame, threshold=0.45, reference_top_k=0).reference_photos == []
    passed.append("D1 参考照按 similarity 逐张排序取 top-K（与均值判定解耦）")


def test_reload_gallery_keeps_photos():
    import cv2
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-gallery-"))
    person = tmp / "妈妈"
    person.mkdir(parents=True)
    img = np.zeros((32, 32, 3), dtype="uint8")
    assert cv2.imwrite(str(person / "1.jpg"), img)
    assert cv2.imwrite(str(person / "2.jpg"), img)
    r = object.__new__(InsightFaceRecognizer)
    r.known_dir = tmp
    r._lock = threading.Lock()
    r._gallery = {}
    r._counts = {}
    r._load_error = ""
    emb = np.array([1.0, 0.0, 0.0], dtype="float32")
    r._app = _FakeFaceApp(_FakeFace(emb))
    counts = r.reload_gallery()
    assert counts == {"妈妈": 2}, counts
    entry = r._gallery["妈妈"]
    assert "mean" in entry and len(entry["photos"]) == 2, entry
    assert all({"path", "emb", "det_score"} <= set(ph) for ph in entry["photos"])
    assert {Path(ph["path"]).name for ph in entry["photos"]} == {"1.jpg", "2.jpg"}
    passed.append("D2 reload_gallery 保留逐张照片向量/路径与新均值结构")


# --------------------------------------------------------------------------- E
def test_rule_specs_prompt_cleaned():
    prompt = preset_prompt("stranger") or ""
    assert STRANGER_MISLEADING_SENTENCE not in prompt, "预置陌生人 prompt 不应再含误导句"
    assert strip_stranger_misleading(
        "A。" + STRANGER_MISLEADING_SENTENCE + "B。" + STRANGER_MISLEADING_SENTENCE
    ) == "A。B。"
    stranger = next(r for r in PRESET_RULES if r["id"] == "stranger")
    assert stranger.get("face_authoritative") is False, "默认走三档（不启用仅人脸裁决）"
    passed.append("E 预置陌生人 prompt 已去误导句 + 运行期清洗幂等 + 默认 face_authoritative=False")


if __name__ == "__main__":
    test_confirmed_zone_prompt_and_override()
    test_uncertain_band_with_reference_photos()
    test_uncertain_band_without_reference_photos()
    test_vlm_client_reference_frames_before_monitor_frames()
    test_face_authoritative_no_vlm()
    test_gallery_photo_topk()
    test_reload_gallery_keeps_photos()
    test_rule_specs_prompt_cleaned()
    print("PASS:", " / ".join(passed))
