"""VLM 提交 / 轮询 / 判定 / 降级 / 候选复核相关方法（从 CameraWorker 机械拆出）。"""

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


def _face_note_summary(face_note: dict, is_event: bool) -> tuple[str, str, str]:
    """从人脸门控快照算出日志用的三个摘要：逐脸匹配名、相似度文案、与 VLM 一致性。

    纯计算：只读入参、不碰 rt。从 _finish_vlm 提取，逻辑逐字保持不变。
    """
    matched = face_note.get("best_name") or ""
    per_face = face_note.get("per_face") or []
    matched_names = "、".join(
        sorted({str(p.get("best_name") or "") for p in per_face if p.get("best_name")})
    ) or (matched or "(无)")
    sim = face_note.get("similarity", "")
    try:
        sim_text = f"，人脸最像 {matched} sim={float(sim):.2f}" if sim != "" else ""
    except (TypeError, ValueError):
        sim_text = ""
    face_stranger = face_note.get("_decision") == "stranger"
    agreement = (
        "一致" if face_stranger == is_event else "不一致"
    ) if face_note else "无人脸门控"
    return matched_names, sim_text, agreement


def _pose_gate_text(pose_note: dict) -> str:
    """把姿态门控快照拼成日志文案；纯计算，从 _finish_vlm 提取。"""
    if not pose_note:
        return ""
    angle = pose_note.get("angle_deg")
    angle_text = "N/A" if angle is None else f"{float(angle):.0f}"
    return (
        f"；姿态门控依据=score={pose_note.get('score')}，躯干={angle_text}°，"
        f"宽高比={pose_note.get('aspect')}，髋高={pose_note.get('hip_rel')}，"
        f"有效关键点={pose_note.get('keypoints_ok')}，"
        f"持续={pose_note.get('held_s')}s/{pose_note.get('frames')}帧，"
        f"剔除证据不足={pose_note.get('rejected_unreliable', 0)}"
    )


class VlmMixin:
    """按职责从 CameraWorker 拆出的 mixin；共享 self 状态，无独立实例状态。"""

    def _submit_vlm(self, rt: RuleRuntime) -> None:
        rule = rt.rule
        if not self.settings.vlm_enabled:
            # 调试模式：仍保留完整采样、门控和窗口，但不发 HTTP、不产生事件。
            # 停留在 TRIGGERED 可持续观察解码错误，避免反复重新触发。
            held = max(0.0, rt.last_active_ts - rt.trigger_ts)
            self._set_rule_state(
                rt,
                PipelineState.TRIGGERED,
                f"VLM 调试跳过（CAMWATCH_VLM_ENABLED=0），持续加密采样 "
                f"{rule.active_interval_s}s/帧，已运行 {held:.1f}s，窗口 {len(rt.window)} 帧",
            )
            rt.window = []
            if not rt.vlm_skip_logged:
                logger.info(
                    "VLM 调试跳过 camera=%s rule=%s（保留采样，不产生事件）",
                    self.camera.id, rule.id,
                )
                rt.vlm_skip_logged = True
            return
        rt.vlm_skip_logged = False
        if rule.use_pose:
            pose_started = float(rt.gate_notes.get("pose", {}).get("started_ts", 0.0))
            frames = _pick_pose_frames(
                rt.window, rule.vlm_max_frames,
                started_ts=pose_started, trigger_ts=rt.trigger_ts,
            )
        else:
            frames = _pick_frames(rt.window, rule.vlm_max_frames)
        # 块①：缓存首次帧，瞬态错误重试时复用同一帧窗口，不重走门控、不重发候选。
        rt.retry_frames = frames
        # 状态文案由 _launch_vlm 按"实际送检帧数"设置（预算裁剪后才是真值）
        self._launch_vlm(rt, frames, update_status=True)


    def _load_reference_photos(
        self, face_note: dict[str, Any], limit: int = 2
    ) -> list[tuple[Any, dict[str, Any]]]:
        """读取不确定带的家人参考照片（已按 similarity 降序），返回 (图像, 元数据)。

        文件缺失/损坏时跳过并告警，不影响主帧送检；最多取 limit 张（默认 top1-2）。
        """
        photos = face_note.get("reference_photos") or []
        loaded: list[tuple[Any, dict[str, Any]]] = []
        for meta in photos[:limit]:
            path = str(meta.get("path") or "")
            if not path:
                continue
            img = None
            try:
                import cv2
                import numpy as np
                data = np.fromfile(path, dtype=np.uint8)
                if data.size:
                    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
            except Exception as exc:  # noqa: BLE001
                logger.warning("家人参考照读取异常 %s: %s", path, exc)
            if img is None:
                logger.warning("家人参考照不可用，已跳过: %s", path)
                continue
            loaded.append((img, meta))
        return loaded


    def _vlm_inputs(self, rt: RuleRuntime) -> tuple[str, list[Any]]:
        """按人脸分区生成实际送 VLM 的 prompt 与家人参考照。

        - 明确陌生人区：注入"人脸已判定陌生人"的前置结论（身份已定，VLM 无权推翻），
          不附照片，只让 VLM 复核可疑行为；
        - 不确定带：附 top1-2 最接近的家人照片 + 比对指令，由 VLM 辅助仲裁身份；
        - 其它（无脸门控/未启用/组件兜底）：原样使用规则 prompt。
        """
        rule = rt.rule
        base = rule.vlm_prompt or ""
        face_note = rt.gate_notes.get("face") or {}
        decision = face_note.get("_decision")
        if not rule.use_face or not face_note or decision not in ("stranger", "uncertain"):
            return base, []
        threshold = float(face_note.get("threshold", rule.face_threshold))
        ceiling = float(face_note.get("stranger_ceiling", threshold))
        if decision == "stranger":
            pick = face_note.get("stranger") or {}
            sim_raw = pick.get("similarity", face_note.get("similarity", 0.0))
            try:
                sim_val = max(0.0, float(sim_raw))
            except (TypeError, ValueError):
                sim_val = 0.0
            prompt = stranger_confirmed_prompt(
                base, similarity=sim_val, threshold=threshold, ceiling=ceiling
            )
            logger.info(
                "摄像头 %s 规则 %s：VLM prompt 按明确陌生人区注入身份结论（sim=%.2f，"
                "阈值 %.2f，确认线 %.2f）；不附参考照",
                self.camera.name, rule.name, sim_val, threshold, ceiling,
            )
            return prompt, []
        refs = self._load_reference_photos(face_note, limit=2)
        if not refs:
            # 没有可用参考照：至少清掉"用行为反推身份"的误导句，让 VLM 仅凭画面判断
            logger.info(
                "摄像头 %s 规则 %s：不确定带无可用参考照，仅清理误导句后送 VLM",
                self.camera.name, rule.name,
            )
            return strip_stranger_misleading(base), []
        sims: list[float] = []
        for item in face_note.get("uncertain") or []:
            try:
                sims.append(float(item.get("similarity", 0.0)))
            except (TypeError, ValueError):
                continue
        if not sims:
            try:
                sims.append(float(face_note.get("similarity", 0.0)))
            except (TypeError, ValueError):
                sims.append(0.0)
        prompt = stranger_uncertain_prompt(
            base, similarity=max(sims), threshold=threshold, ceiling=ceiling,
            references=[meta for _, meta in refs],
        )
        logger.info(
            "摄像头 %s 规则 %s：VLM prompt 按不确定带注入并附参考照 %d 张（%s）",
            self.camera.name, rule.name, len(refs),
            "、".join(
                f"{m.get('name') or '未知'} sim={float(m.get('similarity', 0.0)):.2f}"
                for _, m in refs
            ),
        )
        return prompt, [img for img, _ in refs]


    def _launch_vlm(
        self, rt: RuleRuntime, frames: list[Any], *, update_status: bool = False
    ) -> None:
        """把一批帧提交给 VLM（首次与重试共用）。

        提交前按真实客户端的动态上下文预算主动抽帧：把 prompt 长度与参考照
        都算进去，且保留首尾帧。这样不再出现"选 8 帧 → 客户端裁 7 帧 → 每次
        WARNING"，也不会让真实 token 略超估算时整次请求被 400 拒掉。
        """
        rule = rt.rule
        rt.vlm_started_ts = time.monotonic()
        rt.vlm_elapsed_s = 0.0
        rt.vlm_queue_wait_s = 0.0
        rt.vlm_inference_s = 0.0
        # 三档分区：明确陌生人区注入身份结论，不确定带附家人参考照（重试时同一窗口复用）
        prompt, reference_frames = self._vlm_inputs(rt)
        fn = getattr(self.vlm, "frame_limit", None)
        limit = 0
        if callable(fn):
            try:
                limit = max(1, int(fn(prompt, len(reference_frames))))
            except (TypeError, ValueError):
                try:
                    limit = max(1, int(fn(prompt=prompt, references=len(reference_frames))))
                except Exception:  # noqa: BLE001
                    limit = 0
        if limit and len(frames) > limit:
            logger.info(
                "VLM 提交前按上下文预算抽帧 camera=%s rule=%s: %d -> %d 帧（参考照 %d 张，prompt %d 字）",
                self.camera.name, rule.id, len(frames), limit,
                len(reference_frames), len(prompt),
            )
            frames = trim_frames(frames, limit)
        rt.vlm_frames_sent = len(frames)
        if update_status:
            self._set_rule_state(rt, PipelineState.VLM, f"送 VLM 判定（{len(frames)} 帧）")
        # C3：全局队列按 severity 定优先级（摔倒/漏水 > 陌生人 > 宠物）。
        # StubVlm/VlmClient 不接受 priority，统一由 _submit_vlm_kwargs 生成安全参数。
        submit_kwargs = dict(
            verdict_key=rule.verdict_key,
            verdict_value=rule.verdict_value,
            confidence_key=rule.confidence_key,
            confidence_threshold=rule.confidence_threshold,
        )
        if reference_frames:
            # 仅非空才传，兼容不认识该参数的自定义 VlmAnalyzer（契约已声明，作保险）
            submit_kwargs["reference_frames"] = reference_frames
        if hasattr(self.vlm, "stats"):  # GlobalVlmExecutor 才支持 priority
            submit_kwargs["priority"] = priority_for_severity(rule.severity)
        try:
            rt.vlm_future = self._executor.submit(
                self.vlm.analyze,
                frames,
                prompt,
                rule.vlm_schema,
                **submit_kwargs,
            )
            with self._status_lock:
                self._status.vlm_inflight += 1
        except Exception as exc:  # noqa: BLE001
            self._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error=str(exc)))


    def _poll_vlm(self, now: float) -> None:
        for rt in list(self.runtimes.values()):
            if rt.state != PipelineState.VLM or rt.vlm_future is None:
                continue
            if not rt.vlm_future.done():
                continue  # D1：纯低频轮询，不驱动取帧、不跑 YOLO
            try:
                verdict = rt.vlm_future.result()
            except Exception as exc:  # noqa: BLE001
                verdict = VlmVerdict(False, 0.0, "", {}, error=str(exc))
            rt.vlm_future = None
            # P4：优先用执行器拆好的端到端/排队/推理耗时，回退到本地计时
            rt.vlm_elapsed_s = verdict.elapsed_s or max(0.0, now - rt.vlm_started_ts)
            rt.vlm_queue_wait_s = verdict.queue_wait_s
            rt.vlm_inference_s = verdict.inference_s
            with self._status_lock:
                self._status.vlm_calls += 1
                self._status.vlm_inflight = max(0, self._status.vlm_inflight - 1)
            self._finish_vlm(rt, verdict)


    def _finish_vlm(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        """D7/D8：区分"VLM 失败 / 命中 / 未命中"三种结果。

        失败：短重试冷却（不入长冷却），累计失败次数并在 /api/status 打降级标记；
        命中：按规则冷却，防重复告警；
        未命中：立即回到巡检，不做任何冷却（冷却期是完全不评估的硬静默窗）。
        """
        rule = rt.rule
        now = time.monotonic()
        # 降级态的恢复探测：结果只用于判断 VLM 是否恢复，不走命中/候选/冷却逻辑。
        if rt.probe_inflight:
            rt.probe_inflight = False
            self._finish_probe(rt, verdict)
            return
        if verdict.error:
            # 队列满/排队超时是全局资源竞争（常见于另一摄像头正在长时间推理），
            # 不是本规则的事件冷却。保留原窗口并稍后重试，绝不让 A 的事件把 B 静默掉。
            if verdict.error_class in {"queue_full", "queue_timeout"}:
                self._wait_for_vlm_resource(rt, verdict, now)
                return
            rt.vlm_errors += 1
            retry_s = float(self.settings.vlm_error_retry_s)
            self._update_status(error=f"VLM 错误: {verdict.error}", vlm_failure=True)
            logger.warning(
                "VLM 请求失败 camera=%s rule=%s 第%d次 [%s]: %s",
                self.camera.id, rule.id, rt.vlm_errors,
                verdict.error_class or "unknown", verdict.error,
            )
            # 块①：错误分类 + 有限重试。确定性错误或重试耗尽 → 直接硬失败，
            # 不重走门控、不重发候选，候选记录标记 failed，避免 pending 悬挂与刷屏。
            classify = bool(getattr(self.settings, "vlm_error_classify", True))
            if classify and not verdict.error_class:
                # 直接构造的 verdict（如测试/重试提交失败）没有分类信息，现场补分类。
                retryable, eclass = classify_vlm_error(verdict.error)
                verdict.retryable, verdict.error_class = retryable, eclass
            retryable = (not classify) or verdict.retryable
            max_retries = int(getattr(self.settings, "vlm_max_retries", 2))
            if retryable and rt.vlm_errors <= max_retries:
                # 有缓存帧 → 到期对同一窗口重试；无缓存帧（如测试直接构造失败）→
                # 仍走短 COOLDOWN 兼容旧行为，到期回巡检。
                can_retry_frames = bool(rt.retry_frames)
                rt.retry_pending = can_retry_frames
                # 短重试冷却不写库：重试帧在内存，跨进程恢复没有意义；
                # 但同进程重建时迁移它无害（新 runtime 无 retry_pending，到期直接回巡检）。
                self._set_cooldown(rt, retry_s, now=now, persist=False)
                with self._status_lock:
                    self._status.vlm_retries += 1
                self._set_rule_state(
                    rt, PipelineState.COOLDOWN,
                    f"VLM 瞬态失败（{verdict.error_class or 'unknown'}，第 {rt.vlm_errors} 次），"
                    f"{retry_s:.1f}s 后{'重试同一帧窗口' if can_retry_frames else '重试'}："
                    f"{verdict.error[:100]}",
                )
            else:
                self._hard_fail_vlm(rt, verdict)
            return

        rt.retry_pending = False
        rt.vlm_errors = 0
        self._update_status(vlm_failure=False)
        face_note = rt.gate_notes.get("face") or {}
        # 明确陌生人区：人脸是铁证，VLM 无权推翻身份判断。若 VLM 仍以"是家庭成员"
        # 之类理由判未命中，按人脸结论兜底为命中事件，同时保留 VLM 原判供审计。
        if (
            rule.use_face
            and not bool(getattr(rule, "face_authoritative", False))
            and face_note.get("_decision") == "stranger"
            and not verdict.is_event
        ):
            pick = face_note.get("stranger") or {}
            sim_raw = pick.get("similarity", face_note.get("similarity", 0.0))
            try:
                sim_val = max(0.0, float(sim_raw))
            except (TypeError, ValueError):
                sim_val = 0.0
            ceiling = float(face_note.get("stranger_ceiling", rule.face_threshold))
            vlm_reason = (verdict.reason or "").strip() or "(空)"
            override_reason = (
                f"人脸比对确认陌生人（相似度 {sim_val:.2f} < 确认线 {ceiling:.2f}）；"
                f"VLM 原判未命中（{vlm_reason}），明确陌生人区以人脸结论为准，判定为事件"
            )
            raw = dict(verdict.raw or {})
            # 强制命中后置信度不能留着 VLM 的低分（0.1 之类），否则事件证据里
            # "确认命中"却写着极低置信度，语义自相矛盾。抬到至少规则阈值，
            # 同时在 raw.face_override 里保留 VLM 原分供审计。
            forced_conf = max(float(verdict.confidence or 0.0), float(rule.confidence_threshold))
            raw["face_override"] = {
                "vlm_is_event": False,
                "vlm_confidence": verdict.confidence,
                "vlm_reason": vlm_reason,
                "face_similarity": sim_val,
                "stranger_ceiling": ceiling,
                "confidence_raised_to": forced_conf,
            }
            verdict = replace(
                verdict, is_event=True, confidence=forced_conf,
                reason=override_reason, raw=raw,
            )
            rt.gate_notes["_face_vlm_override"] = True
            logger.info(
                "明确陌生人区 VLM 判未命中，按人脸结论兜底为命中 camera=%s rule=%s："
                "sim=%.2f < 确认线 %.2f，VLM 原 reason=%s",
                self.camera.name, rule.name, sim_val, ceiling, vlm_reason,
            )
        # 命中/未命中都打印最终判定结果：之前 _set_rule_state 只更新内存状态不写日志，
        # 导致"放行 VLM 后看不到任何结果"。这里把判定、置信度、门控依据（人脸匹配到谁）、
        # 送检帧数与耗时一次性落到日志，方便判断是模型判断、阈值还是人脸初筛的问题。
        matched_names, sim_text, agreement = _face_note_summary(face_note, verdict.is_event)
        gates = ",".join(k for k in rt.gate_notes if k) or "(无)"
        # P3：人脸门控与 VLM 结论是否一致，直接落到日志与证据，便于定位"谁判错了"
        rt.gate_notes["_face_vlm_agreement"] = agreement
        # 姿态门控的判定依据此前只在 /api/status 内存态里，事后无法从日志回答
        # "为什么这轮要调 VLM"。这里把分数/角度/持续时长一并落到最终判定日志。
        pose_text = _pose_gate_text(rt.gate_notes.get("pose") or {})
        logger.info(
            "VLM 最终判定 camera=%s rule=%s: %s（conf=%.2f，阈值 %.2f，耗时 %.1fs"
            "[排队 %.1fs / 推理 %.1fs]，%d 帧）；"
            "人脸初筛命中=%s%s，逐脸匹配家人=%s；人脸与VLM结论=%s；参与的门控=%s；reason=%s%s",
            self.camera.name, rule.name,
            "命中→生成事件" if verdict.is_event else "未命中→不生成事件",
            verdict.confidence, rule.confidence_threshold, rt.vlm_elapsed_s,
            rt.vlm_queue_wait_s, rt.vlm_inference_s,
            verdict.frames_used or len(rt.window),
            face_note.get("known", "N/A"), sim_text, matched_names, agreement, gates,
            verdict.reason or "(空)", pose_text,
        )
        if rt.candidate_incident_id:
            # C2：先发的候选事件按 VLM 复核结果更新，不再新建事件（避免重复告警）。
            hit = self._reconcile_candidate(rt, verdict)
            rt.candidate_incident_id = ""
        else:
            hit = self._handle_verdict(rt, verdict)
        if hit:
            self._set_cooldown(rt, rule.cooldown_s, now=now)
            self._set_rule_state(
                rt, PipelineState.COOLDOWN,
                f"判定命中 conf={verdict.confidence:.2f}，冷却 {rule.cooldown_s}s"
                + ("（候选已升级 confirmed）" if rule.candidate_first else ""),
            )
        else:
            # 未命中冷却/退避（2026-12-17）："未命中不冷却"会让常驻画面反复叫 VLM。
            #  - 人脸不确定带由 VLM 仲裁判未命中：同一张脸还在带内时不加冷却会
            #    每 ~30~60s 重复提交，近似占满全局单并发队列 → 至少按规则冷却退避；
            #  - 其它 OBJECT 规则：按 CAMWATCH_VLM_MISS_BACKOFF_S 短退避（0=旧行为），
            #    压住"人持续躺地 / 宠物常驻 / YOLO 误检"造成的调用放大器。
            uncertain_miss = face_note.get("_decision") == "uncertain"
            backoff = (
                float(getattr(self.settings, "vlm_miss_backoff_s", 0.0))
                if rule.trigger_mode != TriggerMode.SCHEDULE else 0.0
            )
            if uncertain_miss:
                backoff = max(backoff, float(rule.cooldown_s))
            if backoff > 0:
                self._set_cooldown(rt, backoff, now=now)
                self._set_rule_state(
                    rt, PipelineState.COOLDOWN,
                    f"判定未命中 conf={verdict.confidence:.2f}，退避 {backoff:.0f}s 后再巡检"
                    + ("（人脸不确定带仲裁未命中）" if uncertain_miss else "")
                    + ("（候选标记 false_positive）" if rule.candidate_first else ""),
                )
            else:
                self._clear_cooldown(rt)
                self._set_rule_state(
                    rt, PipelineState.IDLE,
                    f"判定未命中 conf={verdict.confidence:.2f}，回到巡检（不冷却）"
                    + ("（候选标记 false_positive）" if rule.candidate_first else ""),
                )


    def _wait_for_vlm_resource(
        self, rt: RuleRuntime, verdict: VlmVerdict, now: float,
    ) -> None:
        """全局队列竞争：保留本路事件窗口并等待重试，不写入事件冷却。"""
        if not (rt.probe_pending and rt.vlm_degraded):
            rt.retry_frames = list(rt.retry_frames or rt.window)
            rt.retry_pending = True
        rt.resource_wait_until = now + max(0.5, float(self.settings.vlm_error_retry_s))
        self._clear_cooldown(rt)
        with self._status_lock:
            self._status.vlm_retries += 1
        self._set_rule_state(
            rt, PipelineState.TRIGGERED,
            f"VLM 队列繁忙，保留事件窗口等待重试（{verdict.error[:100]}）",
        )
        logger.info(
            "VLM 资源等待 camera=%s rule=%s（不进入事件冷却）: %s",
            self.camera.id, rt.rule.id, verdict.error,
        )


    def _hard_fail_vlm(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        """块①：确定性错误或重试耗尽——判失败并体面收尾，不再重试。

        若开启 VLM 失败降级且本规则有姿态兜底能力，则进入降级态：用姿态门控
        快照直接发一条摔倒告警，并排一次探测等 VLM 恢复；否则维持旧行为
        （候选标 failed、清重试、回巡检）。
        """
        rule = rt.rule
        now = time.monotonic()
        rt.retry_pending = False
        rt.retry_frames = []
        with self._status_lock:
            self._status.vlm_hard_failures += 1

        # VLM 失败降级：仅 use_pose 规则 + 开关开 + 有姿态门控快照。
        # 到这个函数即"确定性错误或瞬态重试耗尽"，两类都该降级。
        if (
            bool(getattr(self.settings, "vlm_fallback_to_pose", False))
            and rule.use_pose
            and self.pose is not None
            and rt.gate_notes.get("pose")
        ):
            self._enter_fallback(rt, verdict, now)
            return

        # 候选先行时：已发的候选无法被复核，标记 failed（通知不撤回，但库里如实记录）。
        if rt.candidate_incident_id:
            self.db.update_incident_review(
                rt.candidate_incident_id, ReviewStatus.FAILED.value,
                verdict={"error": verdict.error, "error_class": verdict.error_class},
            )
            rt.candidate_incident_id = ""
            rt.candidate_is_cached = False
        self._clear_cooldown(rt)
        self._set_rule_state(
            rt, PipelineState.IDLE,
            f"VLM 失败且不可重试（{verdict.error_class or 'unknown'}）：{verdict.error[:80]}，回巡检",
        )


    def _enter_fallback(self, rt: RuleRuntime, verdict: VlmVerdict, now: float) -> None:
        """进入姿态降级态：发一条降级告警，并安排一次 VLM 恢复探测。"""
        rule = rt.rule
        first_time = not rt.vlm_degraded
        rt.vlm_degraded = True
        pose_note = dict(rt.gate_notes.get("pose") or {})
        if first_time:
            with self._status_lock:
                self._status.pose_fallback_events += 1
                self._status.pose_fallback_active = any(
                    r.vlm_degraded for r in self.runtimes.values()
                )
            self._emit_pose_fallback(rt, verdict, pose_note)

        # 探测帧：优先复用本轮缓存窗口，至少留一帧，保证探测能真正调用 VLM。
        rt.probe_frames = list(rt.window[-2:]) if rt.window else []
        rt.probe_pending = True
        interval = max(1.0, float(getattr(self.settings, "vlm_probe_interval_s", 30.0)))
        self._set_cooldown(rt, interval, now=now, persist=False)
        self._set_rule_state(
            rt, PipelineState.COOLDOWN,
            f"VLM 不可用（{verdict.error_class or 'unknown'}），摔倒已降级为姿态判定"
            f"（score={pose_note.get('score')}）；{interval:.0f}s 后探测 VLM 是否恢复",
        )
        logger.warning(
            "摔倒降级为姿态判定 camera=%s rule=%s: score=%s，躯干=%s°，持续=%ss，"
            "VLM 错误=[%s] %s，%ss 后探测恢复",
            self.camera.name, rule.name, pose_note.get("score"), pose_note.get("angle_deg"),
            pose_note.get("held_s"), verdict.error_class or "unknown", verdict.error[:100], interval,
        )


    def _emit_pose_fallback(
        self, rt: RuleRuntime, verdict: VlmVerdict, pose_note: dict[str, Any]
    ) -> None:
        """用姿态门控快照发一条带 fallback 标记的摔倒告警，处理 candidate 三场景。

        - candidate_first=False（摔倒默认）：直接发一条正式告警；
        - candidate_first=True + 已发候选：候选改标 POSE_FALLBACK，
          其中 coarse_only（未告警）补发正式告警、pending（已告警）不重复通知。
        """
        rule = rt.rule
        raw = {
            "pose_fallback": True,
            "vlm_error": verdict.error,
            "vlm_error_class": verdict.error_class,
            "pose": pose_note,
        }
        angle = pose_note.get("angle_deg")
        angle_text = "N/A" if angle is None else f"{float(angle):.0f}"
        reason = (
            f"VLM 不可用（{verdict.error_class or 'unknown'}），以姿态几何判定摔倒："
            f"score={pose_note.get('score')}，躯干={angle_text}°，"
            f"髋高={pose_note.get('hip_rel')}，持续={pose_note.get('held_s')}s；请人工复核"
        )
        fb_verdict = VlmVerdict(
            is_event=True,
            confidence=float(pose_note.get("score", 0.0)),
            reason=reason,
            raw=raw,
        )
        title = f"[姿态降级] {rule.name}：{reason}"
        if rule.candidate_first and rt.candidate_incident_id:
            self.db.update_incident_review(
                rt.candidate_incident_id, ReviewStatus.POSE_FALLBACK.value,
                verdict={"pose_fallback": True, "vlm_error": verdict.error},
            )
            # coarse_only 候选当初没告警，降级是正式判定，必须补发；pending 已告警不重复。
            if rt.candidate_is_cached:
                self._emit(rt, fb_verdict, rule.id, rule.severity, title, notify=True)
            rt.candidate_incident_id = ""
            rt.candidate_is_cached = False
        else:
            self._emit(rt, fb_verdict, rule.id, rule.severity, title, notify=True)
        with self._status_lock:
            self._status.reviews_done += 1


    def _probe_due(self, now: float, interval: float) -> tuple[bool, float]:
        """全局探测节流：同一摄像头下多个规则共享一个探测节拍，避免 N 倍放大。

        返回 (是否可以探测, 还需等待秒数)。通过时立即占用时戳，保证同刻只有一个规则通过。
        """
        with self._probe_lock:
            elapsed = now - self._last_probe_ts
            if elapsed + 1e-9 >= interval:
                self._last_probe_ts = now
                return True, 0.0
            return False, max(0.0, interval - elapsed)


    def _start_probe(self, rt: RuleRuntime, now: float) -> None:
        """发起一次降级恢复探测：复用缓存帧调一次 VLM，结果走 _finish_vlm 的探测分支。"""
        rule = rt.rule
        interval = max(1.0, float(getattr(self.settings, "vlm_probe_interval_s", 30.0)))
        allowed, _ = self._probe_due(now, interval)
        if not allowed:
            # 本轮让给别的规则，短顺延后重试；这是资源等待，不是事件冷却。
            rt.resource_wait_until = now + 0.5
            self._clear_cooldown(rt)
            self._set_rule_state(rt, PipelineState.TRIGGERED, "等待 VLM 探测资源")
            return
        rt.probe_pending = False
        rt.probe_inflight = True
        with self._status_lock:
            self._status.vlm_probes += 1
        self._set_rule_state(rt, PipelineState.VLM, "降级态：探测 VLM 是否恢复")
        frames = list(rt.probe_frames or rt.retry_frames or rt.window[-2:])
        self._launch_vlm(rt, frames)


    def _finish_probe(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        """探测结果处理：成功则退出降级、下一次事件回到 VLM 原路径；失败保持降级。"""
        rule = rt.rule
        now = time.monotonic()
        if verdict.error_class in {"queue_full", "queue_timeout"}:
            self._wait_for_vlm_resource(rt, verdict, now)
            return
        if verdict.ok:
            logger.info(
                "VLM 恢复（探测成功），退出姿态降级 camera=%s rule=%s: reason=%s",
                self.camera.name, rule.name, verdict.reason or "(空)",
            )
            rt.vlm_degraded = False
            rt.probe_frames = []
            with self._status_lock:
                self._status.pose_fallback_active = any(
                    r.vlm_degraded for r in self.runtimes.values()
                )
            self._clear_cooldown(rt)
            self._set_rule_state(rt, PipelineState.IDLE, "VLM 已恢复，回到正常复核路径")
            return
        # 探测失败：保持降级，安静地再约一次，不重复发降级告警。
        rt.probe_pending = True
        interval = max(1.0, float(getattr(self.settings, "vlm_probe_interval_s", 30.0)))
        self._set_cooldown(rt, interval, now=now, persist=False)
        self._update_status(error=f"降级探测仍失败: {verdict.error}", vlm_failure=True)
        self._set_rule_state(
            rt, PipelineState.COOLDOWN,
            f"VLM 仍不可用（{verdict.error_class or 'unknown'}），保持姿态降级；"
            f"{interval:.0f}s 后重试探测",
        )


    def _reconcile_candidate(self, rt: RuleRuntime, verdict: VlmVerdict) -> bool:
        """C2/块③：VLM 复核候选事件。

        - notify_coarse（PENDING）：命中→confirmed（先发通知不撤回）；未命中→false_positive。
        - coarse_only：命中→把粗判记录标 confirmed，并**新落一条正式事件补发告警**；
          未命中→false_positive 静默（误报零打扰，正是粗判不发的核心收益）。

        返回是否命中（供冷却判断）。VLM 失败不入这里（由错误分支处理）。
        """
        rule = rt.rule
        hit = bool(verdict.is_event)
        status = ReviewStatus.CONFIRMED.value if hit else ReviewStatus.FALSE_POSITIVE.value
        verdict_data = {
            "is_event": verdict.is_event,
            "confidence": verdict.confidence,
            "reason": verdict.reason,
            "raw": verdict.raw,
            "elapsed_s": round(rt.vlm_elapsed_s, 3),
            "queue_wait_s": round(rt.vlm_queue_wait_s, 3),
            "inference_s": round(rt.vlm_inference_s, 3),
            "face_vlm_agreement": rt.gate_notes.get("_face_vlm_agreement", ""),
        }
        updated = self.db.update_incident_review(
            rt.candidate_incident_id, status, verdict=verdict_data
        )
        with self._status_lock:
            self._status.reviews_done += 1
            if not hit:
                self._status.false_positives += 1
        if updated is None:
            # 候选记录异常丢失（如被用户删除）：命中时至少补落一条正式事件。
            logger.warning("候选事件不存在: %s，命中时退回正常落库", rt.candidate_incident_id)
            if hit:
                self._emit(
                    rt, verdict, rule.id, rule.severity,
                    f"{rule.name}：{verdict.reason or 'VLM 判定命中'}",
                )
        else:
            logger.info(
                "候选复核: %s / %s -> %s (conf=%.2f)",
                self.camera.name, rt.candidate_incident_id, status, verdict.confidence,
            )
        # 粗判本地记录（不告警）：命中后补发正式告警事件。
        if hit and rt.candidate_is_cached:
            self._emit(
                rt, verdict, rule.id, rule.severity,
                f"{rule.name}：{verdict.reason or 'VLM 复核确认'}",
            )
        rt.candidate_is_cached = False
        return hit


    def _handle_verdict(self, rt: RuleRuntime, verdict: VlmVerdict) -> bool:
        """返回是否产生了事件（供 _finish_vlm 决定冷却）。"""
        rule = rt.rule
        emitted = False
        if rule.trigger_mode == TriggerMode.SCHEDULE:
            prev = rt.last_verdict
            rt.last_verdict = verdict.is_event
            if prev is None:
                if verdict.is_event:
                    self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}：{rule.description[:40]}")
                    emitted = True
            elif prev != verdict.is_event:
                if verdict.is_event:
                    self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}（状态翻转）")
                    emitted = True
                else:
                    # 恢复通知要发，但不该因此进入长冷却（状态类事件需要继续巡检）
                    self._emit(
                        rt, verdict, f"{rule.id}_recovered", "info",
                        f"{rule.name} 已恢复正常",
                    )
        elif verdict.is_event:
            self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}：{verdict.reason or 'VLM 判定命中'}")
            emitted = True
        return emitted

