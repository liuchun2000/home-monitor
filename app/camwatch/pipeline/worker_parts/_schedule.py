"""规则调度 / 冷却持久化 / 主循环 / 事件步进相关方法。"""

from __future__ import annotations

import time
from typing import Any

from ...models import PipelineState, ReviewStatus, TriggerMode
from ...sensors import clear_runtime_sensor
from ...vision.vlm import VlmVerdict
from ...zones import crop_frame_to_zone, zone_for_rule
from .._worker_common import RuleRuntime, WorkerBase, logger
from ..ring import FrameItem
from ._gate_policy import FaceDecision, decision_from_rt


def _gate_source_text(
    hits: list, gate_notes: dict, pose_independent: bool, face_independent: bool
) -> tuple[str, str]:
    """算出触发来源文案 (source, gate)。纯计算，从 _step_rule 提取，逻辑逐字保持。"""
    names = ",".join(sorted({d.class_name for d in hits})) or "pose:person"
    gate = ""
    if "pose" in gate_notes:
        gate = f"，姿态确认倒地({gate_notes['pose'].get('score')})"
    elif "face" in gate_notes:
        note = gate_notes["face"]
        if note.get("gallery_empty"):
            gate = "，家人库空→见到人即陌生人"
        else:
            pick = note.get("stranger") or {}
            sim_pick = pick.get("similarity", note.get("similarity"))
            gate = (
                f"，人脸确认陌生人(sim={sim_pick}，"
                f"跨帧 {note.get('vote_frames', 1)} 票，"
                f"不确定带 {note.get('unknown_band', 0)})"
            )
    source = (
        f"YOLO 命中关联物 [{names}]"
        if hits else
        "姿态模型检出 person（通用 YOLO 未命中）" if pose_independent
        else "人脸模型直接检出（通用 YOLO 未命中 person）" if face_independent
        else "未知来源"
    )
    return source, gate


class ScheduleMixin(WorkerBase):
    """按职责从 CameraWorker 拆出的 mixin；共享 self 状态，无独立实例状态。"""

    def _cooldown_persist_enabled(self) -> bool:
        """启动时是否使用库里的冷却记录（只控制读取，不控制写入）。"""
        return bool(self.settings.cooldown_persist)


    def _set_cooldown(
        self, rt: RuleRuntime, seconds: float, *, now: float | None = None,
        persist: bool | None = None,
    ) -> None:
        """进入冷却：同时设单调截止与墙上截止，并无条件写库（记录完整）。

        写库与全局开关无关：开关只决定启动时是否"使用"库记录（start() 里判断），
        因此库里始终保留完整冷却记录。persist=False 仅用于瞬态短重试
        （重试帧在内存、跨进程恢复无意义），跳过写库。
        """
        with self._cooldown_lock:
            if now is None:
                now = time.monotonic()
            rt.cooldown_until = now + seconds
            rt.cooldown_until_wall = time.time() + seconds if seconds > 0 else 0.0
            # 无条件写库（记录完整）：开关不参与写入判断；仅瞬态短重试 persist=False 跳过。
            do_persist = persist is not False
            if do_persist:
                try:
                    if seconds > 0:
                        self.db.set_cooldown(self.camera.id, rt.rule.id, rt.cooldown_until_wall)
                    else:
                        self.db.delete_cooldown(self.camera.id, rt.rule.id)
                except Exception:  # noqa: BLE001 - 冷却持久化失败不影响告警主流程
                    logger.warning(
                        "冷却持久化失败 camera=%s rule=%s", self.camera.id, rt.rule.id, exc_info=True
                    )


    def _clear_cooldown(self, rt: RuleRuntime) -> None:
        """清除冷却（未命中等场景）：两个截止归零，并无条件删库记录。

        写库无条件，删库也须无条件——否则开关=0 时清除冷却后库里仍留旧记录，
        改开关=1 重启会被误恢复成仍在冷却。
        """
        with self._cooldown_lock:
            rt.cooldown_until = 0.0
            rt.cooldown_until_wall = 0.0
            try:
                self.db.delete_cooldown(self.camera.id, rt.rule.id)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "冷却记录删除失败 camera=%s rule=%s", self.camera.id, rt.rule.id, exc_info=True
                )


    def reset_cooldown(self, rule_id: str) -> dict[str, Any]:
        """立即重置指定规则的冷却：清内存、清库，冷却中的规则回到巡检。

        仅在规则处于 COOLDOWN 时改状态；其他状态只清理残留记录，避免干扰在途 VLM。
        返回 was_cooling 供调用方提示用户。
        """
        rt = self.runtimes.get(rule_id)
        if rt is None:
            return {
                "camera_id": self.camera.id, "rule_id": rule_id,
                "was_cooling": False, "reset": False, "reason": "rule_not_found",
            }
        with self._cooldown_lock:
            was_cooling = rt.state == PipelineState.COOLDOWN
            # VLM 在途时清 retry_frames 会让随后那次瞬态失败无法"重试同一帧窗口"
            # （只能重走门控、重新取帧）。此时只清冷却记录，保留重试帧缓存。
            inflight = rt.state == PipelineState.VLM or rt.vlm_future is not None
            if not inflight:
                rt.retry_pending = False
                rt.retry_frames = []
                rt.resource_wait_until = 0.0
            self._clear_cooldown(rt)
            if was_cooling:
                self._set_rule_state(rt, PipelineState.IDLE, "手动重置冷却")
            else:
                # 非冷却状态不改 state（可能正在 VLM），只同步状态数组里的截止字段。
                with self._status_lock:
                    for entry in self._status.rules:
                        if entry.get("rule_id") == rule_id:
                            entry["cooldown_until_wall"] = 0.0
                            entry["updated_at"] = time.time()
                            break
        return {
            "camera_id": self.camera.id, "rule_id": rule_id,
            "was_cooling": was_cooling, "reset": True, "remaining_s": 0.0,
        }


    def reset_cooldowns(self) -> dict[str, Any]:
        """重置本摄像头下所有规则的冷却，不触碰其他摄像头。"""
        results = [self.reset_cooldown(rule_id) for rule_id in list(self.runtimes)]
        return {
            "camera_id": self.camera.id,
            "reset": bool(results),
            "reset_count": sum(1 for item in results if item["reset"]),
            "was_cooling_count": sum(1 for item in results if item["was_cooling"]),
            "rules": results,
        }


    def export_cooldowns(self) -> dict[str, dict[str, float]]:
        """导出仍在冷却的规则状态，供 worker 重建时迁移。

        返回 {rule_id: {"wall": until_wall, "mono_remaining": 剩余单调秒}}。
        """
        with self._cooldown_lock:
            now_mono = time.monotonic()
            now_wall = time.time()
            out: dict[str, dict[str, float]] = {}
            for rid, rt in self.runtimes.items():
                wall = rt.cooldown_until_wall
                mono_remaining = rt.cooldown_until - now_mono
                if wall > now_wall and mono_remaining > 0:
                    out[rid] = {"wall": wall, "mono_remaining": mono_remaining}
            return out


    def restore_cooldowns(self, saved: dict[str, dict[str, float]]) -> int:
        """把导出的冷却状态恢复到当前 runtimes，返回恢复的条数。

        用 max 合并：只在导出值比当前值更晚到期时才覆盖，取更保守（更长）的冷却。
        """
        with self._cooldown_lock:
            now_mono = time.monotonic()
            restored = 0
            for rid, data in saved.items():
                rt = self.runtimes.get(rid)
                if rt is None:
                    continue
                wall = float(data.get("wall", 0.0))
                mono_remaining = float(data.get("mono_remaining", 0.0))
                if wall <= time.time() or mono_remaining <= 0:
                    continue
                new_until = now_mono + mono_remaining
                if new_until > rt.cooldown_until:
                    rt.cooldown_until = new_until
                    rt.cooldown_until_wall = max(wall, rt.cooldown_until_wall)
                    if rt.state in (PipelineState.IDLE, PipelineState.CONNECTING):
                        self._set_rule_state(
                            rt, PipelineState.COOLDOWN,
                            "恢复冷却",  # 剩余秒数由前端按 cooldown_until_wall 实时计算
                        )
                    restored += 1
            return restored


    def _loop(self) -> None:
        logger.info("worker loop 开始: %s, rules=%s", self.camera.id, list(self.runtimes))
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                # 冷却到期不能依赖新帧：断流/无新帧时 _next_due 虽已到点，主循环却在
                # 取帧前 continue，规则会一直停在 COOLDOWN。每轮先独立推进普通冷却，
                # 保证静默期按墙上/单调时间准确结束；重试与降级探测仍由原分支处理。
                self._expire_cooldowns(now)
                # VLM 等待期间不消费新帧、不跑 YOLO，只低频轮询 future；
                # 后台共享帧源仍持续解码并更新最新帧与预取缓冲，恢复后直接取当前画面。
                self._poll_vlm(now)
                self._sync_stream_health()
                due = self._next_due(now)
                if due is None:
                    # 全部规则都在 VLM 时不驱动分析节拍，
                    # 但仍低频把最新帧放进 ring，避免 VLM 结束后窗口出现时间空洞。
                    self._keepalive_frame(now)
                    self._stop.wait(0.05)
                    continue
                wait = min(max(due - now, 0.0), 0.25)   # 0.25s 上限便于及时响应 stop
                if wait > 0:
                    self._stop.wait(wait)
                    continue

                snapshot = self._frame_source.latest()
                frame = snapshot.frame if snapshot is not None else None
                if frame is None:
                    health = self._stream_health()
                    message = "等待流数据 / 自动重连中"
                    if health.get("reconnect_reason"):
                        message = f"流连接已重建（{str(health['reconnect_reason'])[:60]}），重新同步中"
                    self._update_status(
                        state=PipelineState.CONNECTING,
                        message=message,
                        error=getattr(self._stream, "last_error", "") or "",
                    )
                    # 无帧时按 0.25s 节拍休眠：此时 _next_due 的到期时刻已过期，
                    # 不等待会立即重试并空转占满 CPU；wait 可被 stop 事件立即唤醒。
                    self._stop.wait(0.25)
                    continue

                ts = snapshot.capture_ts
                # 跟踪开启时走独立实例的 track() 拿 track_id；失败回退 detect()。
                # 每帧 prune 过期锚点（内部是轻量字典扫描，仅 track_enabled 时执行）。
                try:
                    if self.track_enabled and self._track_detector is not None:
                        detections = self._track_detector.track(frame)
                        self.identity.prune(ts)
                    else:
                        detections = self.detector.detect(frame) if self.detector else []
                except Exception as exc:  # noqa: BLE001
                    self._update_status(error=f"YOLO 推理失败: {exc}")
                    # 跟踪失败回退普通检测，避免整条链因 track 异常停摆
                    try:
                        detections = self.detector.detect(frame) if self.detector else []
                    except Exception:  # noqa: BLE001
                        detections = []
                self.ring.add(ts, frame, detections)

                with self._status_lock:
                    self._status.samples_total += 1
                    self._status.last_sample_ts = time.time()

                for rt in list(self.runtimes.values()):
                    self._step_rule(rt, ts, frame, detections, now)

            except Exception as exc:  # noqa: BLE001
                logger.exception("worker 循环异常: %s", self.camera.id)
                self._update_status(state=PipelineState.ERROR, error=str(exc))
                self._stop.wait(0.5)
        logger.info("worker loop 结束: %s", self.camera.id)


    @staticmethod
    def _schedule_thumb(frame: Any, width: int = 160) -> Any:
        """把帧降成小灰度图，用于 schedule 规则的廉价帧差（无 cv2 时返回 None）。"""
        try:
            import cv2
            import numpy as np

            if not hasattr(frame, "shape"):
                return None
            h, w = frame.shape[:2]
            if w <= 0 or h <= 0:
                return None
            small = cv2.resize(frame, (width, max(1, int(h * width / w))))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
            return np.asarray(gray, dtype=np.uint8)
        except Exception:  # noqa: BLE001 - 假帧/依赖缺失时按"每轮都送检"处理
            return None


    def _schedule_unchanged(
        self, rt: RuleRuntime, frame: Any, now: float, *, force: bool = False
    ) -> bool:
        """schedule 长周期规则：画面无变化则跳过本轮 VLM（保留最大复核间隔兜底）。

        只对 idle_interval_s >= schedule_gate_min_interval_s 的规则生效，
        短间隔快照类规则（含测试桩）不参与该门控。静止画面下状态不可能翻转，
        跳过 VLM 不会漏掉状态变化；渐变类事件由 schedule_max_interval_s 强制复核。
        """
        rule = rt.rule
        if rule.idle_interval_s < float(self.settings.schedule_gate_min_interval_s):
            return False
        threshold = float(self.settings.schedule_change_threshold)
        if threshold <= 0:
            return False
        thumb = self._schedule_thumb(frame)
        if thumb is None:
            return False
        last = rt.last_schedule_thumb
        changed = True
        if last is not None and last.shape == thumb.shape:
            try:
                import cv2

                diff = float(cv2.absdiff(thumb, last).mean()) / 255.0
                changed = diff >= threshold
            except Exception:  # noqa: BLE001
                changed = True
        rt.last_schedule_thumb = thumb
        if force:
            # 传感器确认触发（wet/open 或命中后恢复）跳过本轮无变化门控，立即送 VLM 复核
            rt.last_schedule_check_ts = now
            return False
        if changed:
            rt.last_schedule_check_ts = now
            return False
        max_interval = float(self.settings.schedule_max_interval_s)
        if max_interval > 0 and now - rt.last_schedule_check_ts >= max_interval:
            rt.last_schedule_check_ts = now
            return False
        return True


    def _expire_cooldowns(self, now: float) -> None:
        """独立推进已到期的普通冷却，不依赖摄像头是否还有新帧。"""
        for rt in list(self.runtimes.values()):
            if (
                rt.state == PipelineState.COOLDOWN
                and now >= rt.cooldown_until
                and not rt.probe_pending
                and not (rt.retry_pending and rt.retry_frames)
            ):
                rt.last_eval_ts = now
                self._clear_cooldown(rt)
                self._set_rule_state(rt, PipelineState.IDLE, "回到巡检")
        # 资源等待也必须独立到期：断流时同样重试已锁定的事件窗口。
        for rt in list(self.runtimes.values()):
            if (
                rt.state == PipelineState.TRIGGERED
                and rt.resource_wait_until > 0.0
                and now >= rt.resource_wait_until
            ):
                rt.resource_wait_until = 0.0
                rt.retry_pending = False
                self._set_rule_state(rt, PipelineState.VLM, "VLM 资源可用，重试原事件窗口")
                if rt.probe_pending and rt.vlm_degraded:
                    self._start_probe(rt, now)
                else:
                    self._launch_vlm(rt, rt.retry_frames)


    def _step_rule(
        self,
        rt: RuleRuntime,
        ts: float,
        frame: Any,
        detections: list[Any],
        now: float,
    ) -> None:
        rule = rt.rule
        if self._step_non_idle(rt, ts, now):
            return

        # ---------------- IDLE：按本规则自己的评估节拍（C1 动态）评估
        if ts - rt.last_eval_ts + 1e-9 < self._eval_interval(rt, now):
            return
        rt.last_eval_ts = ts
        rt.samples += 1

        if rule.trigger_mode == TriggerMode.SCHEDULE:
            # 无关联物事件：巡检到点取当前帧送 VLM（状态翻转才告警）。
            # 绑定了启用区域的规则先裁剪到区域外接矩形，再做无变化门控与送 VLM。
            frame = self._apply_zone(rt, frame)
            # 传感器确认触发时跳过本轮无变化门控（消费一次强制标记）。
            force = bool(rt.sensor_force_check)
            rt.sensor_force_check = False
            # 长周期规则先做无变化门控，静止画面跳过周期 VLM 调用。
            if self._schedule_unchanged(rt, frame, now, force=force):
                self._update_status(
                    state=PipelineState.IDLE, rule=rule.id,
                    message=f"定时巡检 {rule.idle_interval_s:.0f}s/帧，画面无变化，跳过本轮 VLM 判定",
                )
                return
            rt.window = [FrameItem(ts, frame, detections)]
            rt.trigger_ts = ts
            # 不在此启动录像：schedule 规则未命中时不产生事件，预录只会白跑 ffmpeg 到 max_s。
            # 命中/状态翻转真正要发事件时，由 _handle_verdict 调 _ensure_recording 补启。
            self._submit_vlm(rt)
            return

        # OBJECT：普通规则仍由通用 YOLO 命中关联物触发。
        # 摔倒规则例外：姿态模型本身会检出 person 和关键点，必须独立运行，
        # 否则通用 YOLO 把横躺的人误判成 dog/cat 时会漏掉整个人，姿态门控
        # 连被调用的机会都没有。
        wanted = set(rule.trigger_classes)
        hits = [d for d in detections if d.class_name in wanted and d.confidence >= rule.object_min_confidence]
        pose_independent = rule.use_pose and self.pose is not None
        # 人脸初筛同样不依赖通用 YOLO person 框。insightface 自带人脸检测，
        # 人远/背对/倒地导致 YOLO 漏检 person 时，仍可在全图直接检出人脸。
        # CAMWATCH_FACE_INDEPENDENT=0 可关掉这层兜底，画面无人时省掉全图检测。
        face_independent = (
            rule.use_face and self.face is not None
            and bool(self.settings.face_independent)
        )
        if not hits and not pose_independent and not face_independent:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            self._update_status(
                state=PipelineState.IDLE,
                rule=rule.id,
                message=f"巡检采样 {rule.idle_interval_s}s/帧，等待关联物 {sorted(wanted) or '—'}",
            )
            return

        # ---- 初筛：先确认"值不值得叫 VLM"，再决定是否加密采样
        passed, gate_message = self._run_p1_gates(rt, ts, frame, hits)
        if not passed:
            self._update_status(state=PipelineState.IDLE, rule=rule.id, message=gate_message)
            return

        self._begin_triggered(rt, ts, hits, now, pose_independent, face_independent)

    def _apply_zone(self, rt: RuleRuntime, frame: Any) -> Any:
        """schedule 规则按绑定区域裁剪帧（无区域/未启用/关闭 ROI 时原样返回）。

        每次评估刷新绑定：区域 id 变化（改绑/停用/删除）会清掉内存中的
        ``last_verdict`` 并从当前区域重新开始状态识别，同时更新证据门控 ``zone``。
        """
        rule_id = rt.rule.id
        if not bool(self.settings.zone_roi_enabled):
            rt.gate_notes.pop("zone", None)
            return frame
        zone = zone_for_rule(self.db, self.camera.id, rule_id)
        zone_id = zone.id if zone is not None else ""
        if zone_id != rt.zone_id_applied:
            rt.zone_id_applied = zone_id
            rt.last_verdict = None
            rt.gate_notes.pop("zone", None)
            # 区域切换后旧区域的传感器上下文不再适用，等待下次读数重新镜像。
            clear_runtime_sensor(rt)
            rt.gate_notes.pop("sensor", None)
        if zone is None:
            rt.gate_notes.pop("zone", None)
            return frame
        cropped, note = crop_frame_to_zone(
            frame, zone, pad=float(self.settings.zone_roi_pad)
        )
        if note:
            rt.gate_notes["zone"] = note
        else:
            rt.gate_notes.pop("zone", None)
        return cropped

    def _step_non_idle(self, rt: RuleRuntime, ts: float, now: float) -> bool:
        """处理非 IDLE 态（资源等待 / 冷却 / VLM 轮询 / TRIGGERED 加密采样）；已处理返回 True。"""
        rule = rt.rule
        if rt.resource_wait_until > now:
            return True  # 等待全局 VLM 资源；保留窗口，不取新帧、不进入事件冷却
        if rt.state == PipelineState.TRIGGERED and rt.resource_wait_until > 0.0:
            # 正常情况下由 _expire_cooldowns() 先行发起重试；兜底处理直接步进到期的情形。
            rt.resource_wait_until = 0.0
            rt.retry_pending = False
            self._set_rule_state(rt, PipelineState.VLM, "VLM 资源可用，重试原事件窗口")
            self._launch_vlm(rt, rt.retry_frames)
            return True

        if rt.state == PipelineState.COOLDOWN:
            if now >= rt.cooldown_until:
                if rt.probe_pending and rt.vlm_degraded:
                    # 降级态恢复探测：全局节流，避免多规则同时把失败的 VLM 调用放大 N 倍。
                    self._start_probe(rt, now)
                elif rt.retry_pending and rt.retry_frames:
                    # 瞬态错误重试——复用同一帧窗口，不重走门控、不重发候选。
                    rt.retry_pending = False
                    self._set_rule_state(rt, PipelineState.VLM, "瞬态失败后重试同一帧窗口")
                    self._launch_vlm(rt, rt.retry_frames)
                else:
                    rt.state = PipelineState.IDLE
                    rt.last_eval_ts = now
                    self._clear_cooldown(rt)
                    self._set_rule_state(rt, PipelineState.IDLE, "回到巡检")
            return True

        if rt.state == PipelineState.VLM:
            return True  # 由 _poll_vlm 处理

        if rt.state == PipelineState.TRIGGERED:
            if ts - rt.last_active_ts + 1e-9 < rule.active_interval_s:
                return True
            rt.last_active_ts = ts
            rt.window = self._build_window(rt.trigger_ts, ts, rule.pre_buffer_s)
            with self._status_lock:
                self._status.samples_total += 1
            if ts - rt.trigger_ts >= rule.window_s:
                self._submit_vlm(rt)
            else:
                self._update_status(
                    state=PipelineState.TRIGGERED,
                    rule=rule.id,
                    message=(
                        f"加密采样 {rule.active_interval_s}s/帧，窗口 "
                        f"{ts - rt.trigger_ts:.1f}/{rule.window_s:.1f}s，已取 {len(rt.window)} 帧"
                    ),
                )
            return True
        return False

    def _run_p1_gates(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """执行姿态/人脸初筛（含不确定带跨帧投票），返回 (是否通过, 未通过时的状态文案)。"""
        rule = rt.rule
        rt.gate_notes = {}
        if rule.use_pose:
            # hits 为空时姿态模型直接在全图检测；有通用检测框时仍用框做 ROI。
            passed, note = self._pose_gate(rt, ts, frame, hits)
            if not passed:
                return False, note

        if rule.use_face:
            passed, note = self._face_gate(rt, ts, frame, hits)
            # 不确定带 + 跨帧投票在门控外层生效；_face_gate 保持单次判定语义。
            # 组件不可用（退回纯 VLM）时不参与投票，避免把整条链卡死。
            # 两条路线明确分层：
            #   - face_authoritative=True（现场）：人脸是最终裁决，三档都不调 VLM；
            #     跨帧投票照样生效（人脸侧的多帧确认，压住远景单帧误判）；
            #     不确定带由 _face_vote_step 直接拦截，不产生"放行 VLM"的误导日志。
            #   - face_authoritative=False：不确定带才交 VLM 参考照仲裁（_finish_vlm
            #     对未命中加冷却，避免同一张脸反复占用全局单并发队列）。
            voted, vote_note = (True, "") if self.face is None else self._face_vote_step(
                rt, ts, passed, vlm_arbitration=self._face_vlm_arbitration(rt)
            )
            if not passed or not voted:
                return False, note if not passed else vote_note
        return True, ""

    def _begin_triggered(
        self,
        rt: RuleRuntime,
        ts: float,
        hits: list[Any],
        now: float,
        pose_independent: bool,
        face_independent: bool,
    ) -> None:
        """门控通过后进入 TRIGGERED：重置候选态、建窗口、启录像并落候选事件。"""
        rule = rt.rule
        # 进入 TRIGGERED 时清掉持续确认状态，下一次巡检必须重新累计倒地时长
        rt.pose_since = 0.0
        rt.pose_hits = 0
        # 候选事件在门控通过时立即落库，不能带上一轮的 VLM 耗时残留
        rt.vlm_elapsed_s = 0.0
        rt.vlm_queue_wait_s = 0.0
        rt.vlm_inference_s = 0.0
        rt.trigger_ts = ts
        rt.last_active_ts = ts
        rt.window = self._build_window(ts, ts, rule.pre_buffer_s)
        # 门控通过即开始录像（不等 VLM 判定：事发到落库可达 15–120s）
        self._start_recording(rt, ts)
        # 以人脸为准：人脸判 stranger 后不调用 VLM，直接落库告警（跳过候选先行流程，
        # 因为候选先行是为"等 VLM 复核"设计的，这里没有 VLM 复核可等）。
        if (
            rule.use_face
            and self.face is not None
            and bool(getattr(rule, "face_authoritative", False))
            and decision_from_rt(rt) == FaceDecision.STRANGER
        ):
            self._emit_face_authoritative(rt, now)
            return
        source, gate = _gate_source_text(hits, rt.gate_notes, pose_independent, face_independent)
        self._set_rule_state(
            rt,
            PipelineState.TRIGGERED,
            f"{source}{gate} → 采样周期 "
            f"{rule.idle_interval_s}s 切换为 {rule.active_interval_s}s",
        )
        if hits:
            rt.yolo_hits += 1
            # 记录命中的关联物类名（写入 evidence.gates.hit_classes），供宠物状态机
            # 按物种归组（cat/dog）与后续排障回看“到底是哪类目标触发的”。
            rt.gate_notes["hit_classes"] = sorted({
                str(getattr(d, "class_name", "") or "") for d in hits
            } - {""})
            with self._status_lock:
                self._status.yolo_hits += 1

        # C2 候选先行：门控通过即以候选态落库（不等 VLM），把首次告警延迟压到 <3s。
        # 候选使用独立事件类型 xxx_candidate；candidate_notify 决定粗判是否告警。
        if rule.candidate_first:
            # 若上一轮候选仍悬挂（异常路径残留），先标记 superseded，
            # 杜绝它永远 pending。正常流程下 candidate_incident_id 已在复核时清空。
            if rt.candidate_incident_id:
                self.db.update_incident_review(
                    rt.candidate_incident_id, ReviewStatus.SUPERSEDED.value
                )
            notify_coarse = bool(rule.candidate_notify)
            review_status = (
                ReviewStatus.PENDING.value if notify_coarse
                else ReviewStatus.COARSE_ONLY.value
            )
            gate_reason = f"P1 门控通过（{source}{gate}），VLM 复核中"
            candidate_verdict = VlmVerdict(
                is_event=True, confidence=0.0, reason=gate_reason, raw={}
            )
            prefix = "[候选] " if notify_coarse else "[粗判·本地] "
            candidate = self._emit(
                rt,
                candidate_verdict,
                f"{rule.id}_candidate",   # 独立事件类型，便于筛选/统计
                rule.severity,
                f"{prefix}{rule.name}：{gate_reason}",
                review_status=review_status,
                notify=notify_coarse,
            )
            rt.candidate_incident_id = candidate.id
            rt.candidate_is_cached = not notify_coarse
            with self._status_lock:
                self._status.candidates_sent += 1
