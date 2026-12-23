"""证据落地 / 录像 / 落库相关方法。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ...models import Incident, ReviewStatus, now_iso
from ...timeutil import mono_to_local_iso
from ...vision.vlm import VlmVerdict
from .._worker_common import (
    RuleRuntime,
    WorkerBase,
    _EvidenceSnapshot,
    _strip_local_paths,
    logger,
)


class EvidenceMixin(WorkerBase):
    """按职责从 CameraWorker 拆出的 mixin；共享 self 状态，无独立实例状态。"""

    def _start_recording(self, rt: RuleRuntime, trigger_ts: float) -> None:
        """D1：门控通过/定时规则命中时启动事件录像；任何失败都不影响主链路。"""
        rt.recording = None
        rt.recording_bound = False
        if self.recorder is None:
            return
        pre_s = float(self.settings.clip_pre_s or 0.0)
        pre_frames: list[Any] = []
        if pre_s > 0:
            # 优先主环全尺寸帧（640px，时间对齐好）；没有时才用预取小图兜底
            pre_frames = self.ring.window(trigger_ts - pre_s, trigger_ts)
            if not pre_frames:
                pre_frames = self.thumb_ring.window(trigger_ts - pre_s, trigger_ts)
        try:
            handle = self.recorder.start(
                self.camera.id,
                rt.rule.id,
                pre_frames,
                self.latest_frame,
                trigger_ts=trigger_ts,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("事件录像启动失败 camera=%s rule=%s: %s", self.camera.id, rt.rule.id, exc)
            return
        if handle is not None:
            rt.recording = handle

    def _ensure_recording(self, rt: RuleRuntime) -> None:
        """schedule 规则等 VLM 判定命中后，才按触发时刻补启录像（未命中零编码）。"""
        if rt.recording is None:
            self._start_recording(rt, rt.trigger_ts)

    def _cancel_unbound_recording(self, rt: RuleRuntime) -> None:
        """本轮确认不产生（或不告警的）事件时，取消未绑定的录像，避免白录到 max_s。"""
        handle = rt.recording
        if handle is None or rt.recording_bound:
            return
        rt.recording = None
        if self.recorder is None:
            return
        cancel = getattr(self.recorder, "cancel", None)
        if callable(cancel):
            try:
                cancel(handle)
            except Exception as exc:  # noqa: BLE001 - 取消失败不影响主链路
                logger.warning("事件录像取消失败: %s", exc)


    def _emit(
        self,
        rt: RuleRuntime,
        verdict: VlmVerdict,
        incident_type: str,
        severity: str,
        title: str,
        *,
        review_status: str | None = None,
        notify: bool = True,
    ) -> Incident:
        """落库并按 notify 决定是否发通知，返回 Incident。

        review_status 非 None 时标记为候选/复核态（C2），并同步到一等字段。
        notify=False 用于块③粗判本地记录：落库但不告警。
        """
        rule = rt.rule
        frame_path = ""
        evidence_frame: dict[str, Any] = {}
        # P5：证据保存移出主循环（摔倒会逐帧重跑姿态，过去同步阻塞分析节拍）
        evidence_pending = bool(rule.save_evidence and rt.window)
        # P4：事发时刻取窗口首帧墙钟，落库时刻单独记 created_ts
        created = now_iso()
        event = self._event_wall_ts(rt)
        try:
            from datetime import datetime

            delay = max(0.0, (
                datetime.fromisoformat(created) - datetime.fromisoformat(event)
            ).total_seconds())
        except Exception:  # noqa: BLE001 - 时间格式异常不该影响事件落库
            delay = 0.0

        incident = Incident(
            camera_id=self.camera.id,
            space_id=self.camera.space_id,
            rule_id=rule.id,
            incident_type=incident_type,
            severity=severity,
            title=title,
            detail=verdict.reason,
            ts=event,
            event_ts=event,
            created_ts=created,
            evidence={
                "confidence": verdict.confidence,
                "verdict": verdict.raw,
                "idle_interval_s": rule.idle_interval_s,
                "active_interval_s": rule.active_interval_s,
                "window_s": rule.window_s,
                "window_frames": len(rt.window),
                "vlm_frames": rt.vlm_frames_sent or min(rule.vlm_max_frames, len(rt.window)),
                # D6：按帧来源标记统计，不再用 "ts <= trigger_ts" 猜来源
                # （那样会把主 ring 的触发帧误算成预取帧，使验收指标假阳性满足）
                "window_prefetch_frames": sum(1 for it in rt.window if it.source == "prefetch"),
                "window_main_frames": sum(1 for it in rt.window if it.source != "prefetch"),
                # A2/§9 延迟分解：端到端 / 排队 / 推理 三段耗时
                "vlm_elapsed_s": round(rt.vlm_elapsed_s, 3),
                "vlm_queue_wait_s": round(rt.vlm_queue_wait_s, 3),
                "vlm_inference_s": round(rt.vlm_inference_s, 3),
                # P4：事发 vs 落库，排队延迟下两者可差 15~120s
                "event_ts": event,
                "created_ts": created,
                "analysis_delay_s": round(delay, 3),
                # P3：人脸门控与 VLM 结论是否一致
                "face_vlm_agreement": rt.gate_notes.get("_face_vlm_agreement", ""),
                # D15：上下文预算裁剪后的实际输入帧数，便于回看"VLM 到底看了几帧"
                "vlm_frames_used": verdict.frames_used or rt.vlm_frames_sent,
                "vlm_frames_dropped": verdict.frames_dropped,
                "yolo_hits": rt.yolo_hits,
                # P1：姿态/人脸的初筛依据，便于事后回看"为什么这条被判为事件"
                "gates": _strip_local_paths(dict(rt.gate_notes)),
                # 截图选帧依据：摔倒优先选主环里姿态评分最高且已确认倒地的一帧，
                # 避免把触发前站立/正在倒下的窗口中间帧当成事件证据。
                "evidence_frame": evidence_frame,
            },
            frame_path=frame_path,
        )
        if review_status is not None:
            incident.evidence["review_status"] = review_status
            incident.evidence["candidate_first"] = True
            # 一等字段（块③）：供 API/前端直接筛选，不再只藏在 evidence 里。
            incident.is_candidate = True
            incident.review_status = review_status
        incident.coarse_notified = bool(notify)
        self.db.add_incident(incident)
        # D1/D2：把本轮门控通过时启动的录像绑定到事件（编码完成后改名并回填 clip_path）。
        # 粗判本地记录（COARSE_ONLY，不告警）不绑定：句柄留给 VLM 命中后的正式事件，
        # 否则正式告警事件永远拿不到 clip；未命中时由调用方取消该句柄。
        if (
            self.recorder is not None
            and rt.recording is not None
            and review_status != ReviewStatus.COARSE_ONLY.value
        ):
            try:
                self.recorder.bind(rt.recording, incident.id)
                rt.recording_bound = True
            except Exception as exc:  # noqa: BLE001 - 绑定失败不影响事件落库/告警
                logger.warning("事件录像绑定失败: %s", exc)
        if evidence_pending:
            snap = _EvidenceSnapshot(rule=rule, window=list(rt.window), trigger_ts=rt.trigger_ts)
            try:
                self._evidence_executor.submit(self._evidence_task, incident.id, snap, incident_type)
            except Exception as exc:  # noqa: BLE001 - 证据异步失败不影响事件与告警
                logger.warning("证据任务提交失败: %s", exc)
        with self._status_lock:
            self._status.incidents += 1
        if notify and self.on_incident:
            try:
                self.on_incident(incident)
            except Exception as exc:  # noqa: BLE001
                logger.warning("on_incident 回调失败: %s", exc)
        logger.info(
            "事件落库: %s / %s -> %s（notify=%s%s）", self.camera.name, incident_type,
            title, notify, "，粗判本地记录" if not notify else "",
        )
        return incident


    def _event_wall_ts(self, rt: RuleRuntime) -> str:
        """P4：由时序窗口首帧的 monotonic 时间戳反推事发墙钟时刻。

        过去 Incident.ts 取 now_iso()（结论落库时刻），叠加 2s 缓冲 + 窗口 +
        VLM 10~113s + 服务端排队后，典型偏离事发 15~120s。窗口首帧才是可获得的
        最接近"事发"的时间锚点（含 pre_buffer 触发前片段）。
        """
        items = [it.ts for it in rt.window if it.ts > 0]
        mono = min(items) if items else rt.trigger_ts
        if mono <= 0 or time.monotonic() - mono > 86400:
            return now_iso()   # 测试构造的极小时间戳/异常值回退到当前时刻
        return mono_to_local_iso(mono)


    def _evidence_task(
        self, incident_id: str, snap: _EvidenceSnapshot, incident_type: str
    ) -> None:
        """P5：后台选帧存图，再回填事件的 frame_path 与 evidence_frame。"""
        try:
            path, meta = self._save_evidence(snap, incident_type)
        except Exception as exc:  # noqa: BLE001
            logger.warning("证据帧后台保存失败: %s", exc)
            return
        if not path:
            return
        try:
            updated = self.db.update_incident_evidence(incident_id, path, meta)
        except Exception as exc:  # noqa: BLE001
            logger.warning("证据帧回填失败: %s", exc)
            return
        if updated is None:
            # 事件在保存期间被删除：清掉刚写的孤儿图
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass


    def _save_evidence(
        self, rt: RuleRuntime | _EvidenceSnapshot, incident_type: str
    ) -> tuple[str, dict[str, Any]]:
        """保存事件证据图，返回 (路径, 选帧依据)。

        普通规则仍取窗口中间帧，但优先使用主环全尺寸帧。摔倒规则在触发后的
        主环帧中重新做姿态评估，选 ``is_fall`` 且评分最高的一帧；同分时选更晚
        的帧，以避开刚倒地、姿态尚未稳定的瞬间。没有可用姿态结果时退回主环
        末帧，而不是冒险截取触发前的站立帧。
        """
        if not rt.window:
            return "", {}
        try:
            import cv2
        except ImportError:  # pragma: no cover
            return "", {}
        folder = Path(self.settings.evidence_dir) / self.camera.id
        folder.mkdir(parents=True, exist_ok=True)

        main_items = [it for it in rt.window if it.source != "prefetch"]
        candidates = main_items or rt.window
        strategy = "main_window_middle" if main_items else "window_middle"
        item = candidates[len(candidates) // 2]
        best_assess: Any = None
        best_item_ts = item.ts
        if rt.rule.use_pose:
            strategy = "fall_pose_best" if self.pose is not None else "fall_main_last"
            item = candidates[-1]
            if self.pose is not None:
                wanted = set(rt.rule.trigger_classes)
                for candidate in candidates:
                    # 只把本规则关联物的检测框（摔倒=person）作为姿态 ROI；
                    # 倒地人通用 YOLO 常只检出 bed/bottle 等非 person 框，
                    # 若整包传进去会被裁成床框 ROI，姿态必然判不出倒地。
                    hits = [
                        d for d in candidate.detections
                        if getattr(d, "class_name", "") in wanted
                        and getattr(d, "confidence", 0.0) >= rt.rule.object_min_confidence
                    ]
                    assessments = self._pose_assessments(candidate.frame, hits)
                    if not assessments:
                        continue
                    assess = max(
                        (a for a in assessments if getattr(a, "is_fall", False)),
                        key=lambda a: a.score,
                        default=None,
                    )
                    # 同分优先更晚的稳定躺姿帧；is_fall 必须为真，不能用
                    # 最高分但仍是站立/弯腰的帧冒充摔倒证据。
                    if assess is not None and (
                        best_assess is None
                        or (assess.score, candidate.ts) >= (best_assess.score, best_item_ts)
                    ):
                        item = candidate
                        best_item_ts = candidate.ts
                        best_assess = assess
                if best_assess is None:
                    strategy = "fall_main_last_no_pose"

        name = f"{int(time.time())}_{incident_type}_{item.ts:.2f}.jpg"
        path = folder / name
        try:
            if not cv2.imwrite(str(path), item.frame):
                raise OSError("cv2.imwrite returned False")
            return str(path), {
                "strategy": strategy,
                "source": item.source,
                "frame_ts": round(item.ts, 3),
                # frame_ts 是 monotonic 绝对秒（重启后无法解释），补一个可读墙钟
                "frame_wall_ts": (
                    mono_to_local_iso(item.ts)
                    if time.monotonic() - item.ts <= 86400 else ""
                ),
                "after_trigger_s": round(max(0.0, item.ts - rt.trigger_ts), 3),
                "pose_score": None if best_assess is None else round(best_assess.score, 3),
                "pose": None if best_assess is None else best_assess.as_dict(),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("证据帧保存失败: %s", exc)
            return "", {}
