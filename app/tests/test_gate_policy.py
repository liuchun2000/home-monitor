"""门控策略层单测：契约读口 + ThreeBandPolicy 表驱动判定（D 阶段）。

策略是纯计算对象：不构造 worker、不碰数据库、不调 logger，直接喂 FaceGateContext
即可覆盖所有判定分支；现有 10+ 门控测试文件继续作为零行为变化的端到端基线。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from camwatch.pipeline.worker_parts._gate_policy import (
    FaceDecision, FaceGateContext, FaceGateDecision, FaceGateLog, ThreeBandPolicy,
    _classify_per_face, _face_detail_lines, decision_from_note, decision_from_rt,
)


class FakeFa:
    def __init__(
        self,
        *,
        faces: int = 1,
        similarity: float = 0.0,
        best_name: str = "",
        reason: str = "no face",
        gallery_size: int = 3,
        per_face: list[dict] | None = None,
        reference_photos: list[dict] | None = None,
    ) -> None:
        self.faces = faces
        self.similarity = similarity
        self.best_name = best_name
        self.reason = reason
        self.gallery_size = gallery_size
        self.per_face = per_face
        self.reference_photos = reference_photos or []

    def as_dict(self) -> dict:
        return {
            "faces": self.faces,
            "similarity": round(self.similarity, 3),
            "best_name": self.best_name,
            "reason": self.reason,
            "per_face": self.per_face or [],
            "reference_photos": self.reference_photos,
        }


def _ctx(
    fa: FakeFa,
    *,
    rule: SimpleNamespace | None = None,
    hits: list | None = None,
    band: float = 0.2,
    arbitration: bool = True,
    id_dec: object = None,
    no_face_log: bool = False,
) -> FaceGateContext:
    rule = rule or SimpleNamespace(
        name="陌生人", face_threshold=0.45, face_empty_as_stranger=True,
    )
    return FaceGateContext(
        camera_name="前门", fa=fa, hits=hits if hits is not None else [object()],
        rule=rule, settings=SimpleNamespace(face_unknown_band=band),
        band=band, ceiling=float(rule.face_threshold) - band,
        arbitration=arbitration, id_dec=id_dec, no_face_log=no_face_log,
    )


def _anchor(kind: str = "stranger", label: str = "陌生人") -> SimpleNamespace:
    return SimpleNamespace(
        label=label, kind=kind, similarity=0.12, face_px=42.0, det_score=0.9, hits=3,
        as_dict=lambda: {"label": label, "kind": kind},
    )


def _id_dec(anchor: SimpleNamespace, source: str = "observe") -> SimpleNamespace:
    return SimpleNamespace(
        decided=True, anchor=anchor, kind=anchor.kind, source=source,
        reason="继承轨迹锚点",
    )


def test_decision_contract_is_string_compatible() -> None:
    assert FaceDecision.STRANGER == "stranger"
    assert str(FaceDecision.UNCERTAIN) == "uncertain"
    assert isinstance(FaceDecision.KNOWN, str)
    assert json.dumps({"_decision": FaceDecision.STRANGER}) == '{"_decision": "stranger"}'
    assert decision_from_note({"_decision": "stranger"}) == FaceDecision.STRANGER
    assert decision_from_note(None) is None
    assert decision_from_note({}) is None
    assert decision_from_note({"_decision": "legacy_unknown"}) is None
    assert decision_from_rt(SimpleNamespace(face_decision="skip")) == FaceDecision.SKIP
    assert decision_from_rt(SimpleNamespace(face_decision="")) is None
    assert decision_from_rt(object()) is None


@pytest.mark.parametrize(
    ("per_face", "expected", "passed", "note_key"),
    [
        ([{"known": False, "similarity": 0.10, "best_name": "张三"}],
         FaceDecision.STRANGER, True, "stranger"),
        ([{"known": False, "similarity": 0.25, "best_name": "张三"}],
         FaceDecision.UNCERTAIN, True, "uncertain"),
        ([{"known": True, "similarity": 0.45, "best_name": "家人"}],
         FaceDecision.KNOWN, False, None),
        ([{"known": True, "similarity": 0.80, "best_name": "家人"},
          {"known": False, "similarity": 0.10, "best_name": "张三"}],
         FaceDecision.STRANGER, True, "stranger"),
    ],
)
def test_three_band_per_face_boundaries(
    per_face: list[dict], expected: FaceDecision, passed: bool, note_key: str | None
) -> None:
    """ceiling = 0.45 - 0.20 = 0.25：< ceiling 陌生人，[0.25, 0.45) 不确定，>= 0.45 家人。"""
    out = ThreeBandPolicy().decide(_ctx(FakeFa(per_face=per_face)))
    assert out.decision == expected
    assert out.passed is passed
    note = out.note or {}
    if note_key:
        assert note.get("_decision") == expected
        assert note_key in note
    else:
        assert note == {}, "家人分支沿用旧行为，不覆盖 gate_notes['face']"
    if note_key:
        assert note.get("stranger_ceiling") == 0.25
        assert note.get("unknown_band") == 0.2
    assert out.log is not None and out.log.level == 20


@pytest.mark.parametrize(
    ("empty_as_stranger", "expected", "passed"),
    [(True, FaceDecision.STRANGER, True), (False, FaceDecision.SKIP, False)],
)
def test_gallery_empty_policy(empty_as_stranger: bool, expected: FaceDecision, passed: bool) -> None:
    rule = SimpleNamespace(
        name="陌生人", face_threshold=0.45, face_empty_as_stranger=empty_as_stranger,
    )
    out = ThreeBandPolicy().decide(_ctx(FakeFa(gallery_size=0), rule=rule))
    assert out.decision == expected
    assert out.passed is passed
    assert (out.note or {}).get("gallery_empty") is (True if empty_as_stranger else None)


@pytest.mark.parametrize(
    ("kind", "expected", "passed"),
    [("stranger", FaceDecision.STRANGER, True), ("family", FaceDecision.KNOWN, False)],
)
def test_identity_anchor_decisions(kind: str, expected: FaceDecision, passed: bool) -> None:
    dec = _id_dec(_anchor(kind=kind, label="锚点"), source="inherit")
    out = ThreeBandPolicy().decide(_ctx(FakeFa(faces=1, per_face=[]), id_dec=dec))
    assert out.decision == expected
    assert out.passed is passed
    assert (out.note or {}).get("inherited") is True
    assert (out.note or {}).get("_decision") == expected


@pytest.mark.parametrize(
    ("similarity", "expected", "passed"),
    [
        (0.0, FaceDecision.SKIP, False),
        (0.50, FaceDecision.KNOWN, False),
        (0.30, FaceDecision.UNCERTAIN, True),
        (0.10, FaceDecision.STRANGER, True),
    ],
)
def test_no_per_face_compat(similarity: float, expected: FaceDecision, passed: bool) -> None:
    fa = FakeFa(similarity=similarity, best_name="张三")
    out = ThreeBandPolicy().decide(_ctx(fa))
    assert out.decision == expected
    assert out.passed is passed
    if expected in (FaceDecision.UNCERTAIN, FaceDecision.STRANGER):
        assert (out.note or {}).get("_decision") == expected


def test_no_face_branches() -> None:
    fa = FakeFa(faces=0, reason="no face")
    # 画面无人：静默 skip，且默认不输出 debug 日志
    quiet = ThreeBandPolicy().decide(_ctx(fa, hits=[], no_face_log=False))
    assert quiet.decision == FaceDecision.SKIP and quiet.passed is False
    assert quiet.log is None
    verbose = ThreeBandPolicy().decide(_ctx(fa, hits=[], no_face_log=True))
    assert verbose.log is not None and verbose.log.level == 10
    # 检出 person 但无脸、无锚：skip 并给出状态说明
    no_anchor = ThreeBandPolicy().decide(_ctx(fa, hits=[object()]))
    assert no_anchor.decision == FaceDecision.SKIP
    assert "未检出人脸" in no_anchor.reason
    # 无脸帧继承陌生人锚 → 放行
    inherited = ThreeBandPolicy().decide(
        _ctx(fa, hits=[object()], id_dec=_id_dec(_anchor()))
    )
    assert inherited.decision == FaceDecision.STRANGER and inherited.passed is True
    assert (inherited.note or {}).get("inherited") is True


def test_pure_helpers() -> None:
    faces = [
        {"known": False, "similarity": 0.10, "best_name": "甲"},
        {"known": False, "similarity": 0.30},
        {"known": True, "similarity": 0.60},
    ]
    strangers, uncertain, unmatched = _classify_per_face(faces, 0.25)
    assert [p["similarity"] for p in strangers] == [0.10]
    assert [p["similarity"] for p in uncertain] == [0.30]
    assert len(unmatched) == 2
    assert _face_detail_lines([{"similarity": 0.12}, {"best_name": "家人", "similarity": 0.6}]) == (
        "最像家人=未知(sim=0.12)、最像家人=家人(sim=0.60)"
    )


def test_custom_policy_can_replace_decision() -> None:
    """验证 FaceGatePolicy 接口可被自定义对象替换（Step 3 经 registry 注入的契约基础）。"""
    class AlwaysKnownPolicy:
        def decide(self, ctx: FaceGateContext) -> FaceGateDecision:
            return FaceGateDecision(
                decision=FaceDecision.KNOWN, passed=False, reason="自定义策略",
                log=FaceGateLog(20, "自定义策略 camera=%s", (ctx.camera_name,)),
            )

    out = AlwaysKnownPolicy().decide(
        _ctx(FakeFa(per_face=[{"known": False, "similarity": 0.05}]))
    )
    assert out.decision == FaceDecision.KNOWN and out.passed is False
    assert out.note is None
    assert out.log is not None and "自定义策略" in out.log.msg
