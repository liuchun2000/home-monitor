"""默认人脸门控策略（ThreeBandPolicy）与策略内部纯函数。

本模块实现三档门控策略，并从 `camwatch.plugins.gate` 导出契约符号供
`_gate.py` 与内部测试引用；契约本体定义于 `camwatch.contracts`，对外由
`camwatch.plugins` 发布，宿主与插件共享同一份类型对象。
第三方插件请只依赖 `camwatch.plugins`，不要引用本私有模块。

不变量：
  - `ThreeBandPolicy` 不读写 `rt`、不调用 logger：只根据 `FaceGateContext`
    返回 `FaceGateDecision`（含日志规格），由 `_face_gate` 统一落状态与日志。
"""

from __future__ import annotations

import logging
from typing import Any

from ...plugins.gate import (  # noqa: F401 - 本模块导出供内部与测试使用
    FaceDecision,
    FaceGateContext,
    FaceGateDecision,
    FaceGateLog,
    FaceGatePolicy,
    decision_from_note,
    decision_from_rt,
)

__all__ = [
    "FaceDecision", "decision_from_note", "decision_from_rt",
    "FaceGateContext", "FaceGateLog", "FaceGateDecision",
    "FaceGatePolicy", "ThreeBandPolicy", "_classify_per_face", "_face_detail_lines",
]


def _classify_per_face(per_face: list[dict], ceiling: float) -> tuple[list, list, list]:
    """把逐脸比对结果分为 (陌生人, 不确定, 未匹配)。纯计算。

    判据：未匹配 = known 为假；陌生人 = 未匹配中 sim < ceiling；
    不确定 = 未匹配中 sim >= ceiling。
    """
    unmatched = [p for p in per_face if not p.get("known")]
    strangers = [p for p in unmatched if float(p.get("similarity", 0.0)) < ceiling]
    uncertain = [p for p in unmatched if float(p.get("similarity", 0.0)) >= ceiling]
    return strangers, uncertain, unmatched


def _face_detail_lines(faces: list[dict]) -> str:
    """逐脸明细文案：最像家人=X(sim=Y)，以顿号连接。纯计算。"""
    return "、".join(
        f"最像家人={p.get('best_name') or '未知'}(sim={float(p.get('similarity', 0.0)):.2f})"
        for p in faces
    )


def _info_log(msg: str, *args: Any) -> FaceGateLog:
    return FaceGateLog(logging.INFO, msg, args)


class ThreeBandPolicy:
    """默认三档门控策略：明确陌生人 / 不确定带 / 家人。"""

    def decide(self, ctx: FaceGateContext) -> FaceGateDecision:
        fa = ctx.fa
        # ---- 无检出人脸：背对/低头/过远，或继承轨迹锚点
        if fa.faces == 0:
            return self._decide_no_face(ctx)
        # ---- 家人库为空：由规则开关决定放行或保守跳过
        if getattr(fa, "gallery_size", 1) == 0:
            return self._decide_empty_gallery(ctx)
        # ---- 轨迹身份跟踪已锚定：直接采用，跳过逐帧漂移判定
        id_dec = ctx.id_dec
        if id_dec is not None and id_dec.decided and id_dec.anchor is not None:
            return self._decide_anchored(ctx, id_dec)
        per_face = getattr(fa, "per_face", None) or []
        if per_face:
            return self._decide_per_face(ctx, per_face)
        # ---- 兼容未提供 per_face 的组件：仍以规则级阈值为唯一判据
        return self._decide_legacy(ctx)

    def _decide_no_face(self, ctx: FaceGateContext) -> FaceGateDecision:
        fa = ctx.fa
        rule = ctx.rule
        cam = ctx.camera_name
        info = _info_log
        if ctx.hits:
            id_dec = ctx.id_dec
            if id_dec is not None and id_dec.decided and id_dec.anchor is not None:
                a = id_dec.anchor
                decision = (
                    FaceDecision.STRANGER if id_dec.kind == "stranger" else FaceDecision.KNOWN
                )
                note = {
                    "inherited": True,
                    "best_name": a.label,
                    "similarity": round(a.similarity, 3),
                    "face_px": round(a.face_px, 1),
                    "identity": a.as_dict(),
                    "reason": id_dec.reason,
                    "_decision": decision,
                }
                return FaceGateDecision(
                    decision=decision,
                    passed=decision == FaceDecision.STRANGER,
                    note=note,
                    log=info(
                        "摄像头 %s 规则 %s：无脸帧（背对/低头/过远）继承轨迹锚点 %s(%s) → %s",
                        cam, rule.name, a.label, a.kind,
                        "放行裁决" if decision == FaceDecision.STRANGER else "不告警",
                    ),
                )
            return FaceGateDecision(
                decision=FaceDecision.SKIP,
                passed=False,
                reason="检出 person，但未检出人脸，跳过（背对/低头时不误报）",
                log=info(
                    "摄像头 %s 规则 %s：YOLO 检出 person 但未检出可用人脸，"
                    "跳过人脸比对（背对/低头/过远，无轨迹锚点可继承）：%s",
                    cam, rule.name, fa.reason,
                ),
            )
        reason = f"未检出人脸，跳过人脸比对：{fa.reason}"
        log = (
            FaceGateLog(logging.DEBUG, "摄像头 %s 规则 %s：%s", (cam, rule.name, reason))
            if ctx.no_face_log else None
        )
        return FaceGateDecision(
            decision=FaceDecision.SKIP, passed=False, reason=reason, log=log,
        )

    def _decide_empty_gallery(self, ctx: FaceGateContext) -> FaceGateDecision:
        fa = ctx.fa
        rule = ctx.rule
        cam = ctx.camera_name
        info = _info_log
        if getattr(rule, "face_empty_as_stranger", True):
            note = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "gallery_empty": True,
                "empty_policy": "stranger",
                "_decision": FaceDecision.STRANGER,
            }
            return FaceGateDecision(
                decision=FaceDecision.STRANGER,
                passed=True,
                note=note,
                log=info(
                    "摄像头 %s 规则 %s：识别到人脸但家人库为空，按陌生人处理 → "
                    "进入裁决流程（face_empty_as_stranger=1）",
                    cam, rule.name,
                ),
            )
        return FaceGateDecision(
            decision=FaceDecision.SKIP,
            passed=False,
            reason=f"家人库为空，无法确认身份，跳过：{fa.reason}",
            log=info(
                "摄像头 %s 规则 %s：家人库为空，无法确认身份，跳过（face_empty_as_stranger=0）：%s",
                cam, rule.name, fa.reason,
            ),
        )

    def _decide_anchored(self, ctx: FaceGateContext, id_dec: Any) -> FaceGateDecision:
        fa = ctx.fa
        rule = ctx.rule
        cam = ctx.camera_name
        band = ctx.band
        ceiling = ctx.ceiling
        info = _info_log
        a = id_dec.anchor
        decision = FaceDecision.STRANGER if id_dec.kind == "stranger" else FaceDecision.KNOWN
        pick = {
            "similarity": round(a.similarity, 3), "face_px": round(a.face_px, 1),
            "det_score": round(a.det_score, 3), "best_name": a.label,
        }
        note = {
            **fa.as_dict(),
            "threshold": rule.face_threshold,
            "unknown_band": round(band, 3),
            "stranger_ceiling": round(ceiling, 3),
            "inherited": id_dec.source == "inherit",
            "identity": a.as_dict(),
            "stranger": pick,
            "_decision": decision,
        }
        return FaceGateDecision(
            decision=decision,
            passed=decision == FaceDecision.STRANGER,
            note=note,
            log=info(
                "摄像头 %s 规则 %s：轨迹身份跟踪(%s) → %s(%s, sim=%.2f, hits=%d)%s",
                cam, rule.name, id_dec.source, a.label, a.kind,
                a.similarity, a.hits,
                "，放行裁决" if decision == FaceDecision.STRANGER else "，不告警",
            ),
        )

    def _decide_per_face(self, ctx: FaceGateContext, per_face: list[Any]) -> FaceGateDecision:
        fa = ctx.fa
        rule = ctx.rule
        cam = ctx.camera_name
        band = ctx.band
        ceiling = ctx.ceiling
        arbitration = ctx.arbitration
        info = _info_log
        strangers, uncertain, _unmatched = _classify_per_face(per_face, ceiling)
        if strangers:
            pick = min(strangers, key=lambda p: float(p.get("similarity", 0.0)))
            note = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "unknown_band": round(band, 3),
                "stranger_ceiling": round(ceiling, 3),
                "stranger": pick,
                "faces_evaluated": len(per_face),
                "_decision": FaceDecision.STRANGER,
            }
            return FaceGateDecision(
                decision=FaceDecision.STRANGER,
                passed=True,
                note=note,
                log=info(
                    "摄像头 %s 规则 %s：人脸门控单帧判为陌生人（共 %d 张脸，%d 张陌生人：%s，"
                    "阈值 %.2f），待跨帧投票确认（%s）",
                    cam, rule.name, len(per_face), len(strangers),
                    _face_detail_lines(strangers), rule.face_threshold,
                    "确认后送 VLM 复核" if arbitration else "确认后直接告警，不调用 VLM",
                ),
            )
        if uncertain:
            note = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "unknown_band": round(band, 3),
                "stranger_ceiling": round(ceiling, 3),
                "uncertain": uncertain[:10],
                "_decision": FaceDecision.UNCERTAIN,
            }
            refs = len(note.get("reference_photos") or [])
            return FaceGateDecision(
                decision=FaceDecision.UNCERTAIN,
                passed=True,
                note=note,
                log=info(
                    "摄像头 %s 规则 %s：人脸相似度处于不确定带 [%.2f, %.2f)，%s"
                    "（%d 张脸：%s；参考照 %d 张）",
                    cam, rule.name, ceiling, rule.face_threshold,
                    "交 VLM 结合参考照仲裁" if arbitration else "以人脸为准不告警、不调用 VLM",
                    len(uncertain), _face_detail_lines(uncertain), refs,
                ),
            )
        names = "、".join(sorted({str(p.get("best_name") or "") for p in per_face}))
        return FaceGateDecision(
            decision=FaceDecision.KNOWN,
            passed=False,
            reason=f"人脸库命中家人 {names}（{len(per_face)} 张脸），不告警",
            log=info(
                "摄像头 %s 规则 %s：人脸比对识别到家人（%d 张脸，均非陌生人），"
                "家人库命中：%s；不告警",
                cam, rule.name, len(per_face), _face_detail_lines(per_face),
            ),
        )

    def _decide_legacy(self, ctx: FaceGateContext) -> FaceGateDecision:
        fa = ctx.fa
        rule = ctx.rule
        cam = ctx.camera_name
        band = ctx.band
        ceiling = ctx.ceiling
        arbitration = ctx.arbitration
        info = _info_log
        similarity = float(fa.similarity)
        if similarity <= 0.0:
            return FaceGateDecision(
                decision=FaceDecision.SKIP,
                passed=False,
                reason=f"家人库为空或人脸不可比对，跳过：{fa.reason}",
                log=info("摄像头 %s 规则 %s：人脸不可比对，跳过：%s", cam, rule.name, fa.reason),
            )
        if similarity >= rule.face_threshold:
            return FaceGateDecision(
                decision=FaceDecision.KNOWN,
                passed=False,
                reason=f"人脸库命中家人 {fa.best_name or ''}（sim={similarity:.2f}），不告警",
                log=info(
                    "摄像头 %s 规则 %s：人脸比对识别到家人 %s（sim=%.2f ≥ 阈值 %.2f），"
                    "非陌生人，不告警",
                    cam, rule.name, fa.best_name or "未知", similarity, rule.face_threshold,
                ),
            )
        if similarity >= ceiling:
            note = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "unknown_band": round(band, 3),
                "stranger_ceiling": round(ceiling, 3),
                "uncertain": [{
                    "similarity": round(similarity, 3),
                    "best_name": fa.best_name or "",
                    "known": False,
                }],
                "_decision": FaceDecision.UNCERTAIN,
            }
            refs = len(note.get("reference_photos") or [])
            return FaceGateDecision(
                decision=FaceDecision.UNCERTAIN,
                passed=True,
                note=note,
                log=info(
                    "摄像头 %s 规则 %s：人脸相似度 %.2f 落在不确定带 [%.2f, %.2f)，%s（参考照 %d 张）",
                    cam, rule.name, similarity, ceiling, rule.face_threshold,
                    "交 VLM 结合参考照仲裁" if arbitration else "以人脸为准不告警、不调用 VLM",
                    refs,
                ),
            )
        note = {
            **fa.as_dict(), "threshold": rule.face_threshold,
            "unknown_band": round(band, 3), "stranger_ceiling": round(ceiling, 3),
            "_decision": FaceDecision.STRANGER,
        }
        return FaceGateDecision(
            decision=FaceDecision.STRANGER,
            passed=True,
            note=note,
            log=info(
                "摄像头 %s 规则 %s：人脸门控单帧判为陌生人（最像家人 %s，sim=%.2f < 阈值 %.2f），"
                "待跨帧投票确认（%s）",
                cam, rule.name, fa.best_name or "未知", similarity, rule.face_threshold,
                "确认后送 VLM 复核" if arbitration else "确认后直接告警，不调用 VLM",
            ),
        )
