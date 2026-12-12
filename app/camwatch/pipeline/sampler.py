"""动态采样状态机（核心）。

一个摄像头一个 worker：共享一条流、一次 YOLO 推理、一个帧缓冲；
每个启用的事件规则有独立的运行时状态与采样节拍。

巡检期：以最快规则的 idle_interval 取帧，各规则按自己的 idle_interval 决定是否评估。
命中关联物：该规则切到 active_interval 加密采样，并把 [触发前 pre_buffer, 当前] 的帧
            持续累积成时序窗口。
窗口满足 window_s：取窗口内最多 vlm_max_frames 帧送 VLM，判定后进入 cooldown。

因此"采样周期可控"落在三处配置：
  idle_interval_s / active_interval_s / window_s（都可在管理界面改，无需改代码）。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..db import Database
from ..models import Camera, CameraStatus, EventRule, Incident, PipelineState, TriggerMode, now_iso
from ..vision.detector import Detector
from ..vision.vlm import VlmAnalyzer, VlmVerdict
from .ring import FrameItem, FrameRing

logger = logging.getLogger(__name__)


def _pick_frames(items: list[FrameItem], max_frames: int) -> list[Any]:
    """从时序窗口里均匀抽样，控制 token 与请求体大小。"""
    if not items:
        return []
    n = max(1, min(max_frames, len(items)))
    if n == 1:
        return [items[len(items) // 2].frame]
    idxs = [round(i * (len(items) - 1) / (n - 1)) for i in range(n)]
    return [items[i].frame for i in idxs]


class RuleRuntime:
    """单个事件规则在单个摄像头上的运行时状态。"""

    def __init__(self, rule: EventRule) -> None:
        self.rule = rule
        self.state = PipelineState.IDLE
        self.last_eval_ts = 0.0       # 上次巡检评估（monotonic）
        self.last_active_ts = 0.0     # 上次加密采样
        self.trigger_ts = 0.0
        self.cooldown_until = 0.0
        self.window: list[FrameItem] = []
        self.last_verdict: bool | None = None   # schedule 模式状态翻转用
        self.vlm_future: Future[VlmVerdict] | None = None
        self.vlm_started_ts = 0.0     # VLM 提交时刻，_next_due 用它排轮询
        self.yolo_hits = 0
        self.samples = 0
        # P1 初筛状态
        self.pose_since = 0.0         # 连续"疑似倒地"的起始时刻（monotonic）
        self.pose_hits = 0            # 连续倒地帧数
        self.gate_notes: dict[str, Any] = {}   # 本次触发时姿态/人脸的判断依据，写进事件证据


class CameraWorker:
    """按动态节拍取帧、推理、判定、落库的后台线程。"""

    def __init__(
        self,
        camera: Camera,
        rules: list[EventRule],
        settings: Settings,
        db: Database,
        detector: Detector | None,
        vlm: VlmAnalyzer,
        *,
        stream_factory: Callable[[], Any] | None = None,
        pose: Any = None,
        face: Any = None,
        on_incident: Callable[[Incident], None] | None = None,
    ) -> None:
        self.camera = camera
        self.settings = settings
        self.db = db
        self.detector = detector
        self.vlm = vlm
        self.pose = pose
        self.face = face
        self.on_incident = on_incident
        self.runtimes: dict[str, RuleRuntime] = {r.id: RuleRuntime(r) for r in rules}
        self.ring = FrameRing(settings.ring_max_frames)
        # P1-3：预触发小图缓冲。后台线程按固定 fps 抓缩略帧，
        # 触发时用它的触发前片段 + 主 ring 的触发后片段拼窗口，解决"缓冲只有一帧"。
        self.prefetch_enabled = bool(settings.prefetch_enabled) and any(
            r.trigger_mode == TriggerMode.OBJECT and r.pre_buffer_s > 0 for r in rules
        )
        self.prefetch_fps = max(1.0, float(settings.prefetch_fps))
        self.prefetch_width = max(80, int(settings.prefetch_width))
        self.thumb_ring = FrameRing(settings.ring_max_frames)
        self._stream = (stream_factory() if stream_factory else self._default_stream())
        self._stream_lock = threading.Lock()   # VideoCapture 非线程安全：主循环与预取线程共用
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"vlm-{camera.id}")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._prefetch_thread: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._status = CameraStatus(
            camera_id=camera.id,
            camera_name=camera.name,
            state=PipelineState.CONNECTING,
        )

    # ---------------------------------------------------------------- setup
    def _default_stream(self) -> Any:
        from ..streaming.source import VideoStream, resolve_url

        url = resolve_url(
            self.camera.pull_url,
            self.camera.source_type,
            self.settings.media_rtsp_base,
            self.camera.ingest_path,
        )
        return VideoStream(url, target_width=self.settings.frame_width)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=f"camwatch-{self.camera.id}", daemon=True
        )
        self._thread.start()
        if self.prefetch_enabled:
            self._prefetch_thread = threading.Thread(
                target=self._prefetch_loop,
                name=f"camwatch-prefetch-{self.camera.id}",
                daemon=True,
            )
            self._prefetch_thread.start()
        logger.info(
            "摄像头管道启动: %s (%s) prefetch=%s",
            self.camera.name, self.camera.pull_url, self.prefetch_enabled,
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for th in (self._thread, self._prefetch_thread):
            if th and th.is_alive():
                th.join(timeout=timeout)
        try:
            with self._stream_lock:
                self._stream.close()
        except Exception:  # noqa: BLE001
            pass
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._update_status(state=PipelineState.STOPPED, message="已停止")

    # ---------------------------------------------------------------- prefetch (P1-3)
    def _prefetch_loop(self) -> None:
        """后台按固定 fps 抓小图，塞进 thumb_ring。

        与取帧主循环共享同一个 VideoCapture，因此读操作统一加 _stream_lock。
        只存画面（不跑 YOLO），检测仍由主循环按采样节拍做——这是"预取很便宜"的关键。
        """
        interval = 1.0 / self.prefetch_fps
        logger.info("预取线程启动: %s @ %.1ffps w=%d", self.camera.id, self.prefetch_fps, self.prefetch_width)
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                with self._stream_lock:
                    frame = self._stream.read(latest=True)
                if frame is not None:
                    thumb = self._thumbnail(frame)
                    self.thumb_ring.add(time.monotonic(), thumb)
                    with self._status_lock:
                        self._status.prefetch_frames += 1
            except Exception as exc:  # noqa: BLE001 - 预取失败不该断掉主管道
                logger.debug("预取帧失败: %s", exc)
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.0, interval - elapsed))
        logger.info("预取线程结束: %s", self.camera.id)

    def _thumbnail(self, frame: Any) -> Any:
        """缩略化：优先 cv2，缺依赖时退回 numpy 切片（无需 opencv 也能自测）。"""
        try:
            h, w = frame.shape[:2]
            if w <= self.prefetch_width:
                return frame
            scale = self.prefetch_width / float(w)
            import cv2  # type: ignore
            return cv2.resize(
                frame, (self.prefetch_width, max(1, int(h * scale))), interpolation=cv2.INTER_AREA
            )
        except Exception:  # noqa: BLE001
            try:
                step = max(1, frame.shape[1] // self.prefetch_width)
                return frame[::step, ::step]
            except Exception:  # noqa: BLE001
                return frame

    def _build_window(self, trigger_ts: float, end_ts: float, pre_buffer_s: float) -> list[FrameItem]:
        """拼时序窗口：触发前用预取小图，触发后用主 ring 全尺寸帧。

        预取关闭或还没攒到帧时，退回原来从主 ring 取触发前帧的行为（完全兼容 P1-2）。
        """
        pre: list[FrameItem] = []
        if self.prefetch_enabled:
            pre = self.thumb_ring.window(trigger_ts - pre_buffer_s, trigger_ts)
        # 触发后片段从触发时刻起（含触发那一帧），与 pre 按时间无缝衔接、不重复
        post = self.ring.window(trigger_ts, end_ts)
        if pre:
            return pre + post
        # 没有预取帧时退回 P1-2：整段都从主 ring 取（含触发前）
        return self.ring.window(trigger_ts - pre_buffer_s, end_ts)

    def get_status(self) -> CameraStatus:
        with self._status_lock:
            return self._status.model_copy(deep=True)

    # ---------------------------------------------------------------- status helpers
    def _update_status(
        self,
        *,
        state: PipelineState | None = None,
        rule: str | None = None,
        message: str | None = None,
        error: str | None = None,
        sample: bool = False,
        hit: bool = False,
        vlm_call: bool = False,
        incident: bool = False,
    ) -> None:
        with self._status_lock:
            s = self._status
            if state is not None:
                s.state = state
            if rule is not None:
                s.active_rule = rule
            if message is not None:
                s.message = message
            if error is not None:
                s.last_error = error
            if sample:
                s.samples_total += 1
            if hit:
                s.yolo_hits += 1
            if vlm_call:
                s.vlm_calls += 1
                s.last_sample_ts = time.time()
            if incident:
                s.incidents += 1
            s.updated_at = time.time()
        if state is not None:
            self.db.set_camera_status(self.camera.id, state.value)

    def _set_rule_state(self, rt: RuleRuntime, state: PipelineState, message: str) -> None:
        rt.state = state
        self._update_status(
            state=state,
            rule=rt.rule.id,
            message=f"[{rt.rule.name}] {message}",
            error="",
        )

    # ---------------------------------------------------------------- main loop
    def _loop(self) -> None:
        logger.info("worker loop 开始: %s, rules=%s", self.camera.id, list(self.runtimes))
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                due = self._next_due(now)
                wait = min(max(due - now, 0.0), 0.25)   # 0.25s 上限便于及时响应 stop
                if wait > 0:
                    self._stop.wait(wait)
                    continue

                self._poll_vlm(now)

                with self._stream_lock:
                    frame = self._stream.read(latest=True)
                if frame is None:
                    self._update_status(
                        state=PipelineState.CONNECTING,
                        message="等待流数据 / 自动重连中",
                        error=getattr(self._stream, "last_error", "") or "",
                    )
                    continue

                ts = time.monotonic()
                try:
                    detections = self.detector.detect(frame) if self.detector else []
                except Exception as exc:  # noqa: BLE001
                    self._update_status(error=f"YOLO 推理失败: {exc}")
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

    def _next_due(self, now: float) -> float:
        """下一次取帧时刻 = 所有规则下一次动作时刻的最小值。"""
        dues: list[float] = []
        for rt in self.runtimes.values():
            rule = rt.rule
            if rt.state == PipelineState.IDLE:
                dues.append(rt.last_eval_ts + rule.idle_interval_s)
            elif rt.state == PipelineState.TRIGGERED:
                dues.append(rt.last_active_ts + rule.active_interval_s)
            elif rt.state == PipelineState.COOLDOWN:
                dues.append(rt.cooldown_until)
            elif rt.state == PipelineState.VLM:
                # 用绝对时刻：若写成 now+0.05，每轮都会重新等待，永远进不到 _poll_vlm
                dues.append(rt.vlm_started_ts + 0.05)
            else:
                dues.append(now + 0.25)
        return min(dues) if dues else now + 0.5

    # ---------------------------------------------------------------- rule stepping
    def _step_rule(
        self,
        rt: RuleRuntime,
        ts: float,
        frame: Any,
        detections: list[Any],
        now: float,
    ) -> None:
        rule = rt.rule

        if rt.state == PipelineState.COOLDOWN:
            if now >= rt.cooldown_until:
                rt.state = PipelineState.IDLE
                rt.last_eval_ts = now
                self._set_rule_state(rt, PipelineState.IDLE, "回到巡检")
            return

        if rt.state == PipelineState.VLM:
            return  # 由 _poll_vlm 处理

        if rt.state == PipelineState.TRIGGERED:
            if ts - rt.last_active_ts + 1e-9 < rule.active_interval_s:
                return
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
            return

        # ---------------- IDLE：按本规则自己的巡检周期评估
        if ts - rt.last_eval_ts + 1e-9 < rule.idle_interval_s:
            return
        rt.last_eval_ts = ts
        rt.samples += 1

        if rule.trigger_mode == TriggerMode.SCHEDULE:
            # 无关联物事件：巡检到点直接取当前帧送 VLM（状态翻转才告警）
            rt.window = [FrameItem(ts, frame, detections)]
            rt.trigger_ts = ts
            self._submit_vlm(rt)
            return

        # OBJECT：YOLO 命中关联物才切换采样节拍
        wanted = set(rule.trigger_classes)
        hits = [d for d in detections if d.class_name in wanted and d.confidence >= rule.object_min_confidence]
        if not hits:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            self._update_status(
                state=PipelineState.IDLE,
                rule=rule.id,
                message=f"巡检采样 {rule.idle_interval_s}s/帧，等待关联物 {sorted(wanted) or '—'}",
            )
            return

        # ---- P1 初筛：先确认"值不值得叫 VLM"，再决定是否加密采样
        rt.gate_notes = {}
        if rule.use_pose:
            passed, note = self._pose_gate(rt, ts, frame, hits)
            if not passed:
                self._update_status(state=PipelineState.IDLE, rule=rule.id, message=note)
                return

        if rule.use_face:
            passed, note = self._face_gate(rt, ts, frame, hits)
            if not passed:
                self._update_status(state=PipelineState.IDLE, rule=rule.id, message=note)
                return

        rt.yolo_hits += 1
        rt.trigger_ts = ts
        rt.last_active_ts = ts
        rt.window = self._build_window(ts, ts, rule.pre_buffer_s)
        names = ",".join(sorted({d.class_name for d in hits}))
        gate = ""
        if "pose" in rt.gate_notes:
            gate = f"，姿态确认倒地({rt.gate_notes['pose'].get('score')})"
        elif "face" in rt.gate_notes:
            gate = f"，人脸确认陌生人(sim={rt.gate_notes['face'].get('similarity')})"
        self._set_rule_state(
            rt,
            PipelineState.TRIGGERED,
            f"YOLO 命中关联物 [{names}]{gate} → 采样周期 "
            f"{rule.idle_interval_s}s 切换为 {rule.active_interval_s}s",
        )
        with self._status_lock:
            self._status.yolo_hits += 1

    # ---------------------------------------------------------------- P1 初筛
    def _pose_gate(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """姿态确认：单帧倒地 + 持续 pose_confirm_s 才放行。

        返回 (是否放行, 说明)。未配置姿态模型时直接放行，行为退回 P0。
        """
        rule = rt.rule
        if self.pose is None:
            return True, ""
        try:
            assess = self.pose.estimate(frame, boxes=[d.bbox for d in hits])
        except Exception as exc:  # noqa: BLE001 - 模型异常不该断掉管道
            self._update_status(error=f"姿态估计失败: {exc}")
            return True, ""

        if assess is None:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            return False, "检出 person，但姿态关键点不足，暂不触发"

        threshold = rule.pose_fall_threshold
        if assess.score < threshold:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            return False, f"检出 person，姿态未倒地（{assess.reason}，阈值 {threshold:.2f}）"

        if rt.pose_since == 0.0:
            rt.pose_since = ts
            rt.pose_hits = 1
        else:
            rt.pose_hits += 1
        held = ts - rt.pose_since
        if held + 1e-9 < rule.pose_confirm_s:
            return False, (
                f"姿态疑似倒地，持续确认 {held:.1f}/{rule.pose_confirm_s:.1f}s（{assess.reason}）"
            )

        rt.gate_notes["pose"] = {**assess.as_dict(), "held_s": round(held, 2), "frames": rt.pose_hits}
        return True, ""

    def _face_gate(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """人脸比对：只有"确认是陌生人"才放行；家人、没脸、库为空都跳过。

        没检出人脸时跳过是刻意的：家人背对镜头、低头干活时也会没有正脸，
        那种情况放行会天天误报；这类画面交给 VLM 的价值也不高。
        """
        rule = rt.rule
        if self.face is None:
            return True, ""
        try:
            fa = self.face.recognize(frame, boxes=[d.bbox for d in hits])
        except Exception as exc:  # noqa: BLE001
            self._update_status(error=f"人脸比对失败: {exc}")
            return True, ""

        if fa.faces == 0:
            return False, "检出 person，但未检出人脸，跳过（背对/低头时不误报）"

        similarity = float(fa.similarity)
        if similarity >= rule.face_threshold and fa.best_name:
            return False, f"人脸库命中家人 {fa.best_name}（sim={similarity:.2f}），不告警"

        if not fa.best_name and similarity <= 0.0:
            return False, f"家人库为空或人脸不可比对，跳过：{fa.reason}"

        rt.gate_notes["face"] = {**fa.as_dict(), "threshold": rule.face_threshold}
        return True, ""

    # ---------------------------------------------------------------- VLM
    def _submit_vlm(self, rt: RuleRuntime) -> None:
        rule = rt.rule
        frames = _pick_frames(rt.window, rule.vlm_max_frames)
        self._set_rule_state(rt, PipelineState.VLM, f"送 VLM 判定（{len(frames)} 帧）")
        rt.vlm_started_ts = time.monotonic()
        try:
            rt.vlm_future = self._executor.submit(
                self.vlm.analyze,
                frames,
                rule.vlm_prompt,
                rule.vlm_schema,
                verdict_key=rule.verdict_key,
                verdict_value=rule.verdict_value,
                confidence_key=rule.confidence_key,
                confidence_threshold=rule.confidence_threshold,
            )
        except Exception as exc:  # noqa: BLE001
            self._finish_vlm(rt, VlmVerdict(False, 0.0, "", {}, error=str(exc)))

    def _poll_vlm(self, now: float) -> None:
        for rt in list(self.runtimes.values()):
            if rt.state != PipelineState.VLM or rt.vlm_future is None:
                continue
            if not rt.vlm_future.done():
                rt.vlm_started_ts = time.monotonic()  # 未就绪则顺延下一次轮询，避免忙等
                continue
            try:
                verdict = rt.vlm_future.result()
            except Exception as exc:  # noqa: BLE001
                verdict = VlmVerdict(False, 0.0, "", {}, error=str(exc))
            rt.vlm_future = None
            with self._status_lock:
                self._status.vlm_calls += 1
            self._finish_vlm(rt, verdict)

    def _finish_vlm(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        rule = rt.rule
        now = time.monotonic()
        self._handle_verdict(rt, verdict)
        rt.cooldown_until = now + rule.cooldown_s
        self._set_rule_state(
            rt,
            PipelineState.COOLDOWN,
            f"判定完成 is_event={verdict.is_event} conf={verdict.confidence:.2f}，冷却 {rule.cooldown_s}s",
        )
        if verdict.error:
            self._update_status(error=f"VLM 错误: {verdict.error}")

    def _handle_verdict(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        rule = rt.rule
        if rule.trigger_mode == TriggerMode.SCHEDULE:
            prev = rt.last_verdict
            rt.last_verdict = verdict.is_event
            if prev is None:
                if verdict.is_event:
                    self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}：{rule.description[:40]}")
            elif prev != verdict.is_event:
                if verdict.is_event:
                    self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}（状态翻转）")
                else:
                    self._emit(
                        rt, verdict, f"{rule.id}_recovered", "info",
                        f"{rule.name} 已恢复正常",
                    )
        elif verdict.is_event:
            self._emit(rt, verdict, rule.id, rule.severity, f"{rule.name}：{verdict.reason or 'VLM 判定命中'}")

    # ---------------------------------------------------------------- emit
    def _emit(
        self,
        rt: RuleRuntime,
        verdict: VlmVerdict,
        incident_type: str,
        severity: str,
        title: str,
    ) -> None:
        rule = rt.rule
        frame_path = ""
        if rule.save_evidence and rt.window:
            frame_path = self._save_evidence(rt, incident_type)

        incident = Incident(
            camera_id=self.camera.id,
            space_id=self.camera.space_id,
            rule_id=rule.id,
            incident_type=incident_type,
            severity=severity,
            title=title,
            detail=verdict.reason,
            ts=now_iso(),
            evidence={
                "confidence": verdict.confidence,
                "verdict": verdict.raw,
                "idle_interval_s": rule.idle_interval_s,
                "active_interval_s": rule.active_interval_s,
                "window_s": rule.window_s,
                "window_frames": len(rt.window),
                "vlm_frames": min(rule.vlm_max_frames, len(rt.window)),
                # P1-3：窗口里有多少帧来自预取小图（触发前）与全尺寸采样（触发后）
                "window_prefetch_frames": sum(
                    1 for it in rt.window if it.ts <= rt.trigger_ts and self.prefetch_enabled
                ) if self.prefetch_enabled else 0,
                "yolo_hits": rt.yolo_hits,
                # P1：姿态/人脸的初筛依据，便于事后回看"为什么这条被判为事件"
                "gates": dict(rt.gate_notes),
            },
            frame_path=frame_path,
        )
        self.db.add_incident(incident)
        with self._status_lock:
            self._status.incidents += 1
        if self.on_incident:
            try:
                self.on_incident(incident)
            except Exception as exc:  # noqa: BLE001
                logger.warning("on_incident 回调失败: %s", exc)
        logger.info("事件落库: %s / %s -> %s", self.camera.name, incident_type, title)

    def _save_evidence(self, rt: RuleRuntime, incident_type: str) -> str:
        if not rt.window:
            return ""
        try:
            import cv2
        except ImportError:  # pragma: no cover
            return ""
        folder = Path(self.settings.evidence_dir) / self.camera.id
        folder.mkdir(parents=True, exist_ok=True)
        item = rt.window[len(rt.window) // 2]
        name = f"{int(time.time())}_{incident_type}_{item.ts:.2f}.jpg"
        path = folder / name
        try:
            cv2.imwrite(str(path), item.frame)
            return str(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("证据帧保存失败: %s", exc)
            return ""