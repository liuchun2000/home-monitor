"""姿态 / 人脸 / 身份门控相关方法（从 CameraWorker 机械拆出）。"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ...config import Settings
from ...db import Database
from ...models import (
    Camera, CameraStatus, EventRule, Incident, PipelineState, ReviewStatus, TriggerMode, now_iso,
)
from ...rule_specs import (
    stranger_confirmed_prompt, stranger_uncertain_prompt, strip_stranger_misleading,
)
from ...vision.detector import Detector
from ...vision.identity import IdentityDecision, IdentityTracker
from ...timeutil import mono_to_local_iso
from ...vision.vlm import VlmAnalyzer, VlmVerdict, classify_vlm_error, trim_frames
from ...vision.vlm_executor import priority_for_severity
from ..ring import FrameItem, FrameRing


from .._worker_common import (
    RuleRuntime, _EvidenceSnapshot, _strip_local_paths, _pick_frames, _pick_pose_frames,
    resolve_track_enabled, logger,
)


def _classify_per_face(per_face: list[dict], ceiling: float) -> tuple[list, list, list]:
    """把逐脸比对结果分为 (陌生人, 不确定, 未匹配)。纯计算，从 _face_gate 提取。

    判据与内联代码逐字一致：未匹配 = known 为假；陌生人 = 未匹配中 sim < ceiling；
    不确定 = 未匹配中 sim >= ceiling。
    """
    unmatched = [p for p in per_face if not p.get("known")]
    strangers = [p for p in unmatched if float(p.get("similarity", 0.0)) < ceiling]
    uncertain = [p for p in unmatched if float(p.get("similarity", 0.0)) >= ceiling]
    return strangers, uncertain, unmatched


def _face_detail_lines(faces: list[dict]) -> str:
    """逐脸明细文案：最像家人=X(sim=Y)，以顿号连接。纯计算，从 _face_gate 提取。"""
    return "、".join(
        f"最像家人={p.get('best_name') or '未知'}(sim={float(p.get('similarity', 0.0)):.2f})"
        for p in faces
    )


class GateMixin:
    """按职责从 CameraWorker 拆出的 mixin；共享 self 状态，无独立实例状态。"""

    def _pose_assessments(self, frame: Any, hits: list[Any]) -> list[Any] | None:
        """D5：逐框评估所有 person，不再只看面积最大的那个。

        兼容只实现 estimate 的组件（Stub / 自定义实现）：单值包装成列表。
        返回 None 表示组件异常，调用方退回 P0 行为。
        """
        boxes = [d.bbox for d in hits]
        try:
            fn = getattr(self.pose, "estimate_all", None)
            if callable(fn):
                return list(fn(frame, boxes=boxes) or [])
            assess = self.pose.estimate(frame, boxes=boxes)
            return [assess] if assess is not None else []
        except Exception as exc:  # noqa: BLE001 - 模型异常不该断掉管道
            self._update_status(error=f"姿态估计失败: {exc}")
            return None


    def _pose_reliable(self, a: Any) -> tuple[bool, str]:
        """姿态证据可靠性：挡住"关键点不足时分数退化成只看 person 框"的误报。

        ``assess_pose`` 在肩/髋中点算不出躯干夹角时会丢掉 0.50 的夹角权重并
        按剩余权重归一化，此时仅靠 aspect(0.30) + hip_rel(0.20) 也能凑到阈值
        以上；而 hip_rel 在髋部不可见时以 person 框下缘 ``y2/height`` 兜底，
        站得靠画面下缘 + 框偏宽的人恰好得分很高（2026-12-16 现场复现）。
        这里要求"躯干角度可算"且"有效关键点数达标"，才允许该帧参与累计。
        """
        if getattr(self.settings, "pose_require_angle", True) and getattr(a, "angle_deg", None) is None:
            return False, "躯干角度不可用（肩/髋关键点不足）"
        need = int(getattr(self.settings, "pose_min_keypoints", 0))
        ok = int(getattr(a, "keypoints_ok", 0) or 0)
        if need > 0 and ok < need:
            return False, f"有效关键点 {ok}<{need}"
        return True, ""


    def _pose_gate(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """姿态确认：任一 person 单帧倒地 + 持续 pose_confirm_s 才放行。

        返回 (是否放行, 说明)。未配置姿态模型或组件异常时直接放行，行为退回 P0。
        """
        rule = rt.rule
        if self.pose is None:
            return True, ""
        assessments = self._pose_assessments(frame, hits)
        if assessments is None:
            return True, ""

        threshold = rule.pose_fall_threshold
        raw_candidates = [a for a in assessments if a.score >= threshold]
        candidates = [a for a in raw_candidates if self._pose_reliable(a)[0]]
        if not assessments:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            return False, "检出 person，但姿态关键点不足，暂不触发"
        if not candidates:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            best = max(assessments, key=lambda a: a.score)
            if raw_candidates:
                why = self._pose_reliable(max(raw_candidates, key=lambda a: a.score))[1]
                note = f"姿态证据不足，忽略疑似倒地帧（{why}；最高分 {best.score:.2f}）"
            else:
                note = f"检出 person，姿态未倒地（{best.reason}，阈值 {threshold:.2f}）"
            logger.debug("摄像头 %s 规则 %s：%s", self.camera.name, rule.name, note)
            return False, note

        best = max(candidates, key=lambda a: a.score)
        if rt.pose_since == 0.0:
            rt.pose_since = ts
            rt.pose_hits = 1
        else:
            rt.pose_hits += 1
        held = ts - rt.pose_since
        if held + 1e-9 < rule.pose_confirm_s:
            note = f"姿态疑似倒地，持续确认 {held:.1f}/{rule.pose_confirm_s:.1f}s（{best.reason}）"
            logger.debug("摄像头 %s 规则 %s：%s", self.camera.name, rule.name, note)
            return False, note

        rt.gate_notes["pose"] = {
            **best.as_dict(),
            "started_ts": rt.pose_since,
            "held_s": round(held, 2),
            "frames": rt.pose_hits,
            "persons": len(assessments),
            "fall_candidates": len(candidates),
            "rejected_unreliable": len(raw_candidates) - len(candidates),
            "pose_require_angle": bool(getattr(self.settings, "pose_require_angle", True)),
            "pose_min_keypoints": int(getattr(self.settings, "pose_min_keypoints", 0)),
        }
        # 门控放行是"为什么会调 VLM"的唯一线索，必须落日志文件（此前只在 /api/status 内存里）
        logger.info(
            "姿态门控放行 camera=%s rule=%s: score=%.2f，躯干=%s°，宽高比=%.2f，髋高=%.2f，"
            "有效关键点=%d，持续=%.1fs/%d帧（%d人/%d疑似，剔除证据不足%d）→ 加密采样并送 VLM 复核",
            self.camera.name, rule.name, best.score,
            "N/A" if best.angle_deg is None else f"{best.angle_deg:.0f}",
            best.aspect, best.hip_rel, best.keypoints_ok, held, rt.pose_hits,
            len(assessments), len(candidates), len(raw_candidates) - len(candidates),
        )
        # D2：放行后清零，下一次巡检必须重新累计"持续倒地"，不能一劳永逸
        rt.pose_since = 0.0
        rt.pose_hits = 0
        return True, ""


    def _face_vlm_arbitration(self, rt: RuleRuntime) -> bool:
        """本轮人脸结论是否还要交 VLM 仲裁（只有非 authoritative 且组件可用时为 True）。

        现场 face_authoritative=True 时这条恒为 False：日志、投票说明、状态文案
        都不该再出现"放行 VLM / 待确认后才送 VLM"这类与实际流程相反的描述。
        """
        rule = rt.rule
        return (
            bool(rule.use_face)
            and self.face is not None
            and not bool(getattr(rule, "face_authoritative", False))
        )


    def _recognize_face(
        self, frame: Any, boxes: list[Any], threshold: float, *, min_face_px: int | None = None,
    ) -> Any:
        """调用人脸识别器，并索取 top-2 最接近的家人参考照片（不确定带用）。

        兼容不同签名的组件/测试桩：依次尝试 (含摄像头级 min_face_px 的完整参数) →
        (reference_top_k+threshold) → (threshold) → (boxes only)，只有 TypeError 才降级，
        避免把模型内部异常吞掉。老测试桩不认 min_face_px 会自动降一级。
        """
        attempts: tuple[dict[str, Any], ...] = (
            {"boxes": boxes, "threshold": threshold, "reference_top_k": 2,
             "min_face_px": min_face_px},
            {"boxes": boxes, "threshold": threshold, "reference_top_k": 2},
            {"boxes": boxes, "threshold": threshold},
            {"boxes": boxes},
        )
        last_exc: Exception | None = None
        for kwargs in attempts:
            try:
                return self.face.recognize(frame, **kwargs)
            except TypeError as exc:
                last_exc = exc
        raise last_exc or TypeError("face.recognize 签名不兼容")


    @staticmethod
    def _assign_face_to_person(face_bbox: Any, hits: list[Any]) -> int:
        """把一张脸归属到某个 person 检测框：脸框中心落在 person 框内、取面积最小者。

        返回命中的 hits 下标；无命中返回 -1。用于"同框多人一人一锚"，避免身份污染。
        """
        try:
            fx1, fy1, fx2, fy2 = (float(v) for v in face_bbox)
            cx, cy = (fx1 + fx2) / 2.0, (fy1 + fy2) / 2.0
        except (TypeError, ValueError):
            return -1
        best, best_area = -1, float("inf")
        for i, d in enumerate(hits):
            try:
                x1, y1, x2, y2 = (float(v) for v in getattr(d, "bbox", ()))
            except (TypeError, ValueError):
                continue
            if x1 <= cx <= x2 and y1 <= cy <= y2:
                area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
                if area < best_area:
                    best, best_area = i, area
        return best


    def _identity_gate(
        self, rt: RuleRuntime, ts: float, fa: Any, hits: list[Any]
    ) -> IdentityDecision | None:
        """阶段1：把逐帧人脸结果喂给轨迹身份跟踪器，返回已确定的身份决策。

        - 关闭开关(track_enabled=0) → None，调用方完全走旧逻辑；
        - 对每个带 track_id 的 person，用 bbox 归属一张脸，调 identity.observe；
        - 多张脸时"陌生人优先、家人次之"，任一人已建锚/继承即可给出决策；
        - 仍在候选期（未达 top_k）或无有效 track_id → None，落回原逐帧门控。

        注意：本方法只做"身份判定"，不改 fa 本身；门控依据(gate_notes)由调用方补写。
        """
        if not self.track_enabled or self.face is None:
            return None
        per_face = getattr(fa, "per_face", None) or []
        embeddings = getattr(fa, "embeddings", None) or []
        cam = self.camera.id
        # 三档对齐：只有明确区才建锚（家人 sim>=threshold / 陌生人 sim<ceiling）；
        # 不确定带 [ceiling, threshold) 不喂 identity，落回原逻辑由 VLM/以人脸为准处理。
        rule = rt.rule
        thr = float(rule.face_threshold)
        ceiling = thr - max(0.0, float(getattr(self.settings, "face_unknown_band", 0.0)))

        # 收集每个 person track 的观测结果
        stranger_dec: IdentityDecision | None = None
        known_dec: IdentityDecision | None = None
        saw_track = False
        for pidx, pf in enumerate(per_face):
            sim = float(pf.get("similarity", 0.0))
            known = bool(pf.get("known"))
            # 不确定带：交给原门控，不建锚、不继承（避免把"本人远景"锁定成陌生人）
            if not known and sim >= ceiling:
                continue
            hit_i = self._assign_face_to_person(pf.get("bbox"), hits)
            if hit_i < 0:
                continue
            d = hits[hit_i]
            tid = int(getattr(d, "track_id", -1))
            if tid < 0:
                continue  # 无 track_id（detect() 路径）不参与身份跟踪
            saw_track = True
            # 身份标签：家人取姓名；陌生人用统一展示名
            label = str(pf.get("best_name") or "") if known else "陌生人"
            kind = "family" if known else "stranger"
            emb = embeddings[pidx] if pidx < len(embeddings) else None
            dec = self.identity.observe(
                cam, tid, ts=ts, label=label, kind=kind, sim=sim, embedding=emb,
                face_px=float(pf.get("face_px", 0.0)),
                det_score=float(pf.get("det_score", 0.0)),
            )
            if dec.kind == "stranger" and dec.decided:
                stranger_dec = stranger_dec or dec
            elif dec.kind == "known" and dec.decided:
                known_dec = known_dec or dec

        # 背对/侧脸帧：脸没检出，但若这些 person 已有锚，续命并按锚身份继承
        if not per_face and hits:
            for d in hits:
                tid = int(getattr(d, "track_id", -1))
                if tid < 0:
                    continue
                anchor = self.identity.resolve_anchor(cam, tid)
                if anchor is not None:
                    saw_track = True
                    self.identity.touch(cam, tid, ts)
                    dec = IdentityDecision(
                        kind=("known" if anchor.kind == "family" else "stranger"),
                        label=anchor.label, source="inherit",
                        reason=f"无脸帧继承轨迹锚点 {anchor.label}", anchor=anchor,
                    )
                    if dec.kind == "stranger":
                        stranger_dec = stranger_dec or dec
                    else:
                        known_dec = known_dec or dec

        if not saw_track:
            return None
        # 陌生人优先于家人（同框出现陌生人时不能因家人锚而漏报）
        return stranger_dec or known_dec


    def _face_gate(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """人脸比对三档分区：明确陌生人放行；不确定带放行（携参考照交 VLM 仲裁）；家人跳过。

        D4：阈值来源统一为规则级 rule.face_threshold，直接传给识别器，
        避免"识别器用全局阈值判 known、门控用规则阈值判放行"的语义耦合。
        D5：per_face 逐脸判断，家人 + 陌生人同框不再被"最像家人的那张脸"掩盖。
        D3：组件不可用时 deps 会把 self.face 置 None，这里退回 P0 纯 VLM 判断。
        家人库空：rule.face_empty_as_stranger=True（默认）时把检出人脸视为陌生人并放行，
        关掉则退回旧的"库空跳过"保守行为。
        """
        rule = rt.rule
        rt.face_decision = "skip"
        if self.face is None:
            return True, ""
        arbitration = self._face_vlm_arbitration(rt)
        # P3：三档分区——明确陌生人区 < ceiling；不确定带 [ceiling, thr)；家人区 >= thr。
        # 现场本人远景 sim=0.30 / 阈值 0.45 / band 0.20 正落在不确定带。
        band = max(0.0, float(getattr(self.settings, "face_unknown_band", 0.0)))
        ceiling = rule.face_threshold - band
        boxes = [d.bbox for d in hits]
        try:
            fa = self._recognize_face(
                frame, boxes, rule.face_threshold,
                min_face_px=getattr(rule, "face_min_px", None),
            )
        except Exception as exc:  # noqa: BLE001
            self._update_status(error=f"人脸比对失败: {exc}")
            logger.warning("摄像头 %s 规则 %s：人脸比对失败，跳过门控: %s",
                           self.camera.name, rule.name, exc)
            return True, ""

        if fa.faces == 0:
            # fa.faces=0 表示 insightface 全图一张脸都没检出，不等于"YOLO 识别到人"。
            # YOLO 未检出 person + 人脸 0 张 = 画面无人：默认完全静默，别把日志刷满；
            # YOLO 检出 person 却没有可用脸 = 背对/低头/过远：保留一条诊断 INFO。
            if hits:
                # 阶段1：无脸帧若命中已建轨迹锚点，直接继承身份（本方案核心收益）。
                # 家人锚 → 跳过不告警；陌生人锚 → 放行裁决。未建锚则维持原"跳过"行为。
                id_dec = self._identity_gate(rt, ts, fa, hits)
                if id_dec is not None and id_dec.decided and id_dec.anchor is not None:
                    a = id_dec.anchor
                    rt.face_decision = "stranger" if id_dec.kind == "stranger" else "known"
                    rt.gate_notes["face"] = {
                        "inherited": True,
                        "best_name": a.label,
                        "similarity": round(a.similarity, 3),
                        "face_px": round(a.face_px, 1),
                        "identity": a.as_dict(),
                        "reason": id_dec.reason,
                        "_decision": rt.face_decision,
                    }
                    logger.info(
                        "摄像头 %s 规则 %s：无脸帧（背对/低头/过远）继承轨迹锚点 %s(%s) → %s",
                        self.camera.name, rule.name, a.label, a.kind,
                        "放行裁决" if rt.face_decision == "stranger" else "不告警",
                    )
                    return rt.face_decision == "stranger", ""
                logger.info(
                    "摄像头 %s 规则 %s：YOLO 检出 person 但未检出可用人脸，"
                    "跳过人脸比对（背对/低头/过远，无轨迹锚点可继承）：%s",
                    self.camera.name, rule.name, fa.reason,
                )
                return False, "检出 person，但未检出人脸，跳过（背对/低头时不误报）"
            note = f"未检出人脸，跳过人脸比对：{fa.reason}"
            if getattr(self.settings, "face_no_face_log", False):
                logger.debug("摄像头 %s 规则 %s：%s", self.camera.name, rule.name, note)
            return False, note
        if getattr(fa, "gallery_size", 1) == 0:
            # 家人库为空：由开关决定"见到人就当陌生人"还是沿用旧的库空跳过。
            # 默认 face_empty_as_stranger=True，库空且检出人脸即放行触发；
            # 关掉则退回"无法确认身份，跳过"的保守行为（老版本语义）。
            if getattr(rule, "face_empty_as_stranger", True):
                rt.face_decision = "stranger"
                rt.gate_notes["face"] = {
                    **fa.as_dict(),
                    "threshold": rule.face_threshold,
                    "gallery_empty": True,
                    "empty_policy": "stranger",
                    "_decision": "stranger",
                }
                logger.info("摄像头 %s 规则 %s：识别到人脸但家人库为空，按陌生人处理 → 进入裁决流程（face_empty_as_stranger=1）",
                            self.camera.name, rule.name)
                return True, ""
            logger.info("摄像头 %s 规则 %s：家人库为空，无法确认身份，跳过（face_empty_as_stranger=0）：%s",
                        self.camera.name, rule.name, fa.reason)
            return False, f"家人库为空，无法确认身份，跳过：{fa.reason}"

        per_face = getattr(fa, "per_face", None) or []
        # 阶段1：有脸帧先问轨迹身份跟踪器。已建锚/继承到确定身份时直接采用，
        # 跳过逐帧漂移判定；候选期(None)则落回下面的原三档逻辑继续投票/仲裁。
        id_dec = self._identity_gate(rt, ts, fa, hits)
        if id_dec is not None and id_dec.decided and id_dec.anchor is not None:
            a = id_dec.anchor
            rt.face_decision = "stranger" if id_dec.kind == "stranger" else "known"
            pick = {
                "similarity": round(a.similarity, 3), "face_px": round(a.face_px, 1),
                "det_score": round(a.det_score, 3), "best_name": a.label,
            }
            rt.gate_notes["face"] = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "unknown_band": round(band, 3),
                "stranger_ceiling": round(ceiling, 3),
                "inherited": id_dec.source == "inherit",
                "identity": a.as_dict(),
                "stranger": pick,
                "_decision": rt.face_decision,
            }
            logger.info(
                "摄像头 %s 规则 %s：轨迹身份跟踪(%s) → %s(%s, sim=%.2f, hits=%d)%s",
                self.camera.name, rule.name, id_dec.source, a.label, a.kind,
                a.similarity, a.hits,
                "，放行裁决" if rt.face_decision == "stranger" else "，不告警",
            )
            return rt.face_decision == "stranger", ""

        if per_face:
            strangers, uncertain, _unmatched = _classify_per_face(per_face, ceiling)
            if strangers:
                rt.face_decision = "stranger"
                pick = min(strangers, key=lambda p: float(p.get("similarity", 0.0)))
                rt.gate_notes["face"] = {
                    **fa.as_dict(),
                    "threshold": rule.face_threshold,
                    "unknown_band": round(band, 3),
                    "stranger_ceiling": round(ceiling, 3),
                    "stranger": pick,
                    "faces_evaluated": len(per_face),
                    "_decision": "stranger",
                }
                # 识别到人、判为陌生人 → 这里只是单帧门控判定，还要过跨帧投票关
                # （_face_vote_step）确认后才最终裁决；把每张贴脸比对结果也打到日志。
                stranger_detail = _face_detail_lines(strangers)
                logger.info(
                    "摄像头 %s 规则 %s：人脸门控单帧判为陌生人（共 %d 张脸，%d 张陌生人：%s，阈值 %.2f），"
                    "待跨帧投票确认（%s）",
                    self.camera.name, rule.name, len(per_face), len(strangers),
                    stranger_detail, rule.face_threshold,
                    "确认后送 VLM 复核" if arbitration else "确认后直接告警，不调用 VLM",
                )
                return True, ""
            if uncertain:
                # 不确定带：人脸自己拿不准，不再直接拦截，而是放行给 VLM：
                # prompt 注入"不确定"说明，并附 top1-2 最接近的家人参考照让 VLM 做辅助比对。
                rt.face_decision = "uncertain"
                detail = _face_detail_lines(uncertain)
                rt.gate_notes["face"] = {
                    **fa.as_dict(),
                    "threshold": rule.face_threshold,
                    "unknown_band": round(band, 3),
                    "stranger_ceiling": round(ceiling, 3),
                    "uncertain": uncertain[:10],
                    "_decision": "uncertain",
                }
                refs = len(rt.gate_notes["face"].get("reference_photos") or [])
                logger.info(
                    "摄像头 %s 规则 %s：人脸相似度处于不确定带 [%.2f, %.2f)，%s（%d 张脸：%s；参考照 %d 张）",
                    self.camera.name, rule.name, ceiling, rule.face_threshold,
                    "交 VLM 结合参考照仲裁" if arbitration else "以人脸为准不告警、不调用 VLM",
                    len(uncertain), detail, refs,
                )
                return True, ""
            names = "、".join(sorted({str(p.get("best_name") or "") for p in per_face}))
            # 识别到人、但不判为陌生人：把匹配到的家人姓名与相似度也打到日志
            details = _face_detail_lines(per_face)
            logger.info(
                "摄像头 %s 规则 %s：人脸比对识别到家人（%d 张脸，均非陌生人），"
                "家人库命中：%s；不告警",
                self.camera.name, rule.name, len(per_face), details,
            )
            rt.face_decision = "known"
            return False, f"人脸库命中家人 {names}（{len(per_face)} 张脸），不告警"

        # 兼容未提供 per_face 的组件：仍以规则级阈值为唯一判据
        similarity = float(fa.similarity)
        if similarity <= 0.0:
            logger.info("摄像头 %s 规则 %s：人脸不可比对，跳过：%s",
                        self.camera.name, rule.name, fa.reason)
            return False, f"家人库为空或人脸不可比对，跳过：{fa.reason}"
        if similarity >= rule.face_threshold:
            rt.face_decision = "known"
            logger.info(
                "摄像头 %s 规则 %s：人脸比对识别到家人 %s（sim=%.2f ≥ 阈值 %.2f），"
                "非陌生人，不告警",
                self.camera.name, rule.name, fa.best_name or "未知",
                similarity, rule.face_threshold,
            )
            return False, f"人脸库命中家人 {fa.best_name or ''}（sim={similarity:.2f}），不告警"
        if similarity >= ceiling:
            rt.face_decision = "uncertain"
            rt.gate_notes["face"] = {
                **fa.as_dict(),
                "threshold": rule.face_threshold,
                "unknown_band": round(band, 3),
                "stranger_ceiling": round(ceiling, 3),
                "uncertain": [{
                    "similarity": round(similarity, 3),
                    "best_name": fa.best_name or "",
                    "known": False,
                }],
                "_decision": "uncertain",
            }
            refs = len(rt.gate_notes["face"].get("reference_photos") or [])
            logger.info(
                "摄像头 %s 规则 %s：人脸相似度 %.2f 落在不确定带 [%.2f, %.2f)，%s（参考照 %d 张）",
                self.camera.name, rule.name, similarity, ceiling, rule.face_threshold,
                "交 VLM 结合参考照仲裁" if arbitration else "以人脸为准不告警、不调用 VLM",
                refs,
            )
            return True, ""
        rt.face_decision = "stranger"
        rt.gate_notes["face"] = {
            **fa.as_dict(), "threshold": rule.face_threshold,
            "unknown_band": round(band, 3), "stranger_ceiling": round(ceiling, 3),
            "_decision": "stranger",
        }
        logger.info(
            "摄像头 %s 规则 %s：人脸门控单帧判为陌生人（最像家人 %s，sim=%.2f < 阈值 %.2f），"
            "待跨帧投票确认（%s）",
            self.camera.name, rule.name, fa.best_name or "未知", similarity, rule.face_threshold,
            "确认后送 VLM 复核" if arbitration else "确认后直接告警，不调用 VLM",
        )
        return True, ""


    def _effective_frame_too_small_to_anchor(self, rt: RuleRuntime) -> bool:
        """本帧有效陌生人脸是否达不到建锚门槛（脸太小，轨迹这条路走不通）。

        从 gate_notes['face'] 取有效帧的脸短边像素，与建锚门槛 track_anchor_min_px 比较。
        取不到质量信号（测试桩/旧识别器）时返回 False → 保持原多票语义，不退化。
        """
        note = rt.gate_notes.get("face") or {}
        pick = note.get("stranger") or {}
        try:
            face_px = float(pick.get("face_px", 0.0) or 0.0)
        except (TypeError, ValueError):
            return False
        if face_px <= 0:
            # 兼容质量信号放在 quality.face_px 的识别器
            try:
                face_px = float((note.get("quality") or {}).get("face_px", 0.0) or 0.0)
            except (TypeError, ValueError):
                return False
        if face_px <= 0:
            return False
        min_px = float(getattr(self.settings, "track_anchor_min_px", 96.0))
        return face_px < min_px


    def _face_vote_step(
        self, rt: RuleRuntime, ts: float, passed: bool, *, vlm_arbitration: bool = True
    ) -> tuple[bool, str]:
        """P3：跨帧投票——窗口内累计 N 帧明确判陌生人，才放行最终裁决。

        - stranger 票：追加时间戳；
        - known：清空票（明确识别出家人，本轮确认作废）；
        - skip（未检出脸 / 脸过小 / 不够清晰）：不参与投票——既不加票，也**不清票**。
          背对、低头、走快的陌生人在中间几帧看不到脸时，已投的票必须保留，
          否则"走得快就能靠几帧无脸把票洗掉、规避检测"。旧票只按窗口自然过期。
        - uncertain：保持现有票不变、不靠投票。vlm_arbitration=True 时放行交
          VLM 带参考照仲裁；False（face_authoritative）时直接拦截，不告警也不调 VLM。

        每帧先统一淘汰窗口外旧票，保证 face_votes 始终是"窗口内有效票"。
        返回 (是否放行, 说明)。face_vote_frames=1 时等价于旧的单帧行为。

        退化（无法建锚时以有效帧为准）：轨迹开着但本帧脸达不到建锚门槛时，
        轨迹这条路走不通（建不了锚、后续无脸帧也无锚可继承），此时一张"明确判
        陌生人"的有效帧就足以确认，need 降为 1，避免"走得快只有一帧清晰正脸"
        永远凑不够票。能建锚（脸够大）时仍走原多票门槛，靠轨迹继承跨帧确认。
        vlm_arbitration 默认 True 兼容现有调用方（测试桩直接调本方法）。
        """
        need = max(1, int(getattr(self.settings, "face_vote_frames", 1)))
        window = max(0.1, float(getattr(self.settings, "face_vote_window_s", 8.0)))
        decision = rt.face_decision
        # 统一先淘汰窗口外旧票，skip/uncertain 帧同样适用，避免陈旧票无限滞留。
        rt.face_votes = [t for t in rt.face_votes if ts - t <= window]
        if decision == "known":
            # 只有明确识别到家人才作废本轮确认；单纯的"没检出脸"不能清票。
            rt.face_votes.clear()
        elif decision == "stranger" and passed:
            rt.face_votes.append(ts)
            # 退化：轨迹开着但本帧脸达不到建锚门槛 → 无法建锚，以有效帧为准。
            # 轨迹关闭时保持原多票语义（不退化），避免改变未启用轨迹的既有行为。
            if self.track_enabled and self._effective_frame_too_small_to_anchor(rt):
                need = 1
        elif decision == "skip" and rt.face_votes:
            # 无脸/过小脸帧保留已有票（走得快的陌生人不应被中间几帧洗掉），
            # 留一条 debug 便于追溯"票为何没被清空"。
            logger.debug(
                "摄像头 %s 规则 %s：本帧未检出可用脸（skip），保留已投陌生人票 %d/%d，窗口 %.1fs",
                self.camera.name, rt.rule.name, len(rt.face_votes), need, window,
            )
        if passed and decision == "uncertain":
            if not vlm_arbitration:
                logger.info(
                    "摄像头 %s 规则 %s：人脸处于不确定带 → 以人脸为准，不告警、不调用 VLM",
                    self.camera.name, rt.rule.name,
                )
                return False, "人脸相似度处于不确定带：规则以人脸为准，不告警、不调用 VLM"
            logger.info(
                "摄像头 %s 规则 %s：人脸处于不确定带 → 放行 VLM（附参考照仲裁，不走陌生人投票）",
                self.camera.name, rt.rule.name,
            )
            return True, ""
        votes = len(rt.face_votes)
        if not passed or decision != "stranger":
            return False, ""
        if votes < need:
            # 投票未达标不做最终裁决：此前只更新内存状态、日志无任何痕迹，
            # 导致"门控判了陌生人却看不到后续"的误诊。留一条 debug 便于追溯。
            logger.debug(
                "摄像头 %s 规则 %s：人脸门控单帧判为陌生人，但跨帧投票 %d/%d 未达标，"
                "本帧不提交最终裁决（窗口 %.1f%s）",
                self.camera.name, rt.rule.name, votes, need, window, "s",
            )
            return False, (
                f"人脸跨帧确认 {votes}/{need}（不确定带与家人票不计入，"
                f"窗口 {window:.1f}s），继续观察"
            )
        logger.info(
            "摄像头 %s 规则 %s：人脸跨帧确认 %d/%d 帧明确陌生人 → %s",
            self.camera.name, rt.rule.name, votes, need,
            "放行 VLM 复核" if vlm_arbitration else "直接告警（不调用 VLM）",
        )
        rt.face_votes.clear()
        # 把投票证据写进门控依据，事后可回看"为什么这轮被放行"
        if "face" in rt.gate_notes:
            rt.gate_notes["face"]["vote_frames"] = need
            rt.gate_notes["face"]["vote_window_s"] = window
        return True, ""


    def _emit_face_authoritative(self, rt: RuleRuntime, now: float) -> None:
        """face_authoritative=True：人脸判陌生人即最终裁决，不调用 VLM 直接告警。"""
        rule = rt.rule
        note = rt.gate_notes.get("face") or {}
        pick = note.get("stranger") or {}
        sim_raw = pick.get("similarity", note.get("similarity", 0.0))
        try:
            sim_val = max(0.0, float(sim_raw))
        except (TypeError, ValueError):
            sim_val = 0.0
        threshold = float(note.get("threshold", rule.face_threshold))
        ceiling = float(note.get("stranger_ceiling", threshold))
        reason = (
            f"人脸比对确认陌生人（相似度 {sim_val:.2f}，判定阈值 {threshold:.2f}，"
            f"陌生人确认线 {ceiling:.2f}）；规则以人脸为准，未调用 VLM"
        )
        rt.gate_notes["_face_vlm_agreement"] = "人脸为准（未调用 VLM）"
        verdict = VlmVerdict(
            is_event=True,
            confidence=1.0,
            reason=reason,
            raw={"mode": "face_authoritative", "face": _strip_local_paths(note), "vlm_called": False},
        )
        logger.info(
            "人脸为准直接告警 camera=%s rule=%s: 最像家人=%s sim=%.2f < 确认线 %.2f，"
            "不调用 VLM（窗口 %d 帧）",
            self.camera.name, rule.name,
            pick.get("best_name") or note.get("best_name") or "未知",
            sim_val, ceiling, len(rt.window),
        )
        self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}：{reason}")
        self._set_cooldown(rt, rule.cooldown_s, now=now)
        self._set_rule_state(
            rt, PipelineState.COOLDOWN,
            f"人脸判定陌生人（以人脸为准），直接告警，不调用 VLM，冷却 {rule.cooldown_s}s",
        )

