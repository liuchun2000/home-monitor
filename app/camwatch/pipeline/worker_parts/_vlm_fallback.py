"""VLM 失败降级与恢复探测方法（VlmFallbackMixin）。

从 VlmMixin 抽出的独立职责：VLM 确定性失败/重试耗尽后的姿态降级告警、
降级态维持，以及冷却到期后的 VLM 恢复探测。正常提交/轮询/判定链路留在 `_vlm.py`。
"""

from __future__ import annotations

import time
from typing import Any

from ...models import PipelineState, ReviewStatus
from ...vision.vlm import VlmVerdict
from .._worker_common import RuleRuntime, WorkerBase, logger


class VlmFallbackMixin(WorkerBase):
    """VLM 不可用时的降级与探测恢复（共享 self 状态，无独立实例状态）。"""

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
            bool(self.settings.vlm_fallback_to_pose)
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
        self._cancel_unbound_recording(rt)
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
        # 首次降级会落正式告警并绑定录像；已处于降级态时本轮没有事件，取消未绑定录像。
        self._cancel_unbound_recording(rt)

        # 探测帧：优先复用本轮缓存窗口，至少留一帧，保证探测能真正调用 VLM。
        rt.probe_frames = list(rt.window[-2:]) if rt.window else []
        rt.probe_pending = True
        interval = max(1.0, float(self.settings.vlm_probe_interval_s))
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
        interval = max(1.0, float(self.settings.vlm_probe_interval_s))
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
        interval = max(1.0, float(self.settings.vlm_probe_interval_s))
        self._set_cooldown(rt, interval, now=now, persist=False)
        self._update_status(error=f"降级探测仍失败: {verdict.error}", vlm_failure=True)
        self._set_rule_state(
            rt, PipelineState.COOLDOWN,
            f"VLM 仍不可用（{verdict.error_class or 'unknown'}），保持姿态降级；"
            f"{interval:.0f}s 后重试探测",
        )
