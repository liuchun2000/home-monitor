"""姿态 / 人脸 / 身份门控相关方法。"""

from __future__ import annotations

from typing import Any

from ...models import PipelineState
from ...vision.identity import IdentityDecision
from ...vision.vlm import VlmVerdict
from .._worker_common import (
    RuleRuntime,
    WorkerBase,
    _strip_local_paths,
    logger,
)

# `_classify_per_face` 仅在此 re-export，保持既有测试/调用方的 import 路径不变
from ._gate_policy import (
    FaceDecision,  # noqa: F401
    FaceGateContext,
    ThreeBandPolicy,
    _classify_per_face,  # noqa: F401 - 兼容既有测试 import 路径
    _face_detail_lines,  # noqa: F401 - 兼容既有测试 import 路径
    decision_from_rt,
)


class GateMixin(WorkerBase):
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
        if self.settings.pose_require_angle and getattr(a, "angle_deg", None) is None:
            return False, "躯干角度不可用（肩/髋关键点不足）"
        need = int(self.settings.pose_min_keypoints)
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
            "pose_require_angle": bool(self.settings.pose_require_angle),
            "pose_min_keypoints": int(self.settings.pose_min_keypoints),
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

        契约（CONTRACT_VERSION 1.1 起）：``FaceRecognizer.recognize`` 的完整签名即
        第一段 attempts（boxes/threshold/reference_top_k/min_face_px）。下面保留的逐级
        降级只为兼容 1.0 时期的旧测试桩与旧插件，2.0 契约将移除；只有 TypeError 才降级，
        避免把模型内部异常吞掉。新插件请直接按 ``camwatch.plugins.FaceRecognizer`` 实现。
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
        ceiling = thr - max(0.0, float(self.settings.face_unknown_band))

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
        """人脸门控编排：取证据 → 调策略 → 回写 rt / 日志。

        D4：阈值来源统一为规则级 rule.face_threshold，直接传给识别器，
        避免"识别器用全局阈值判 known、门控用规则阈值判放行"的语义耦合。
        D5：per_face 逐脸判断，家人 + 陌生人同框不再被"最像家人的那张脸"掩盖。
        D3：组件不可用时 deps 会把 self.face 置 None，这里退回 P0 纯 VLM 判断。
        判定规则本身收敛到 `FaceGatePolicy`（默认 `ThreeBandPolicy`），可单测、可替换。
        """
        rule = rt.rule
        rt.face_decision = FaceDecision.SKIP
        if self.face is None:
            return True, ""
        arbitration = self._face_vlm_arbitration(rt)
        # P3：三档分区——明确陌生人区 < ceiling；不确定带 [ceiling, thr)；家人区 >= thr。
        # 现场本人远景 sim=0.30 / 阈值 0.45 / band 0.20 正落在不确定带。
        band = max(0.0, float(self.settings.face_unknown_band))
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

        # 轨迹身份跟踪：无脸帧仅在有 hits 时问锚点；有脸帧在家人库非空时问锚点。
        # 候选期(None)落回策略的三档逐帧判定。
        id_dec = None
        if (fa.faces == 0 and hits) or (fa.faces > 0 and getattr(fa, "gallery_size", 1) != 0):
            id_dec = self._identity_gate(rt, ts, fa, hits)

        policy = getattr(self, "face_gate_policy", None) or ThreeBandPolicy()
        outcome = policy.decide(FaceGateContext(
            camera_name=self.camera.name,
            fa=fa, hits=hits, rule=rule, settings=self.settings,
            band=band, ceiling=ceiling, arbitration=arbitration,
            id_dec=id_dec, no_face_log=bool(self.settings.face_no_face_log),
        ))
        rt.face_decision = outcome.decision
        if outcome.note is not None:
            rt.gate_notes["face"] = outcome.note
        if outcome.log is not None:
            logger.log(outcome.log.level, outcome.log.msg, *outcome.log.args)
        return outcome.passed, outcome.reason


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
        min_px = float(self.settings.track_anchor_min_px)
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
        need = max(1, int(self.settings.face_vote_frames))
        window = max(0.1, float(self.settings.face_vote_window_s))
        decision = decision_from_rt(rt)
        # 统一先淘汰窗口外旧票，skip/uncertain 帧同样适用，避免陈旧票无限滞留。
        rt.face_votes = [t for t in rt.face_votes if ts - t <= window]
        if decision == FaceDecision.KNOWN:
            # 只有明确识别到家人才作废本轮确认；单纯的"没检出脸"不能清票。
            rt.face_votes.clear()
        elif decision == FaceDecision.STRANGER and passed:
            rt.face_votes.append(ts)
            # 退化：轨迹开着但本帧脸达不到建锚门槛 → 无法建锚，以有效帧为准。
            # 轨迹关闭时保持原多票语义（不退化），避免改变未启用轨迹的既有行为。
            if self.track_enabled and self._effective_frame_too_small_to_anchor(rt):
                need = 1
        elif decision == FaceDecision.SKIP and rt.face_votes:
            # 无脸/过小脸帧保留已有票（走得快的陌生人不应被中间几帧洗掉），
            # 留一条 debug 便于追溯"票为何没被清空"。
            logger.debug(
                "摄像头 %s 规则 %s：本帧未检出可用脸（skip），保留已投陌生人票 %d/%d，窗口 %.1fs",
                self.camera.name, rt.rule.name, len(rt.face_votes), need, window,
            )
        if passed and decision == FaceDecision.UNCERTAIN:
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
        if not passed or decision != FaceDecision.STRANGER:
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
        if decision_from_rt(rt) != FaceDecision.STRANGER:
            return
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

