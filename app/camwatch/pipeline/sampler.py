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
from ..models import (
    Camera, CameraStatus, EventRule, Incident, PipelineState, ReviewStatus, TriggerMode, now_iso,
)
from ..vision.detector import Detector
from ..vision.vlm import VlmAnalyzer, VlmVerdict, classify_vlm_error
from ..vision.vlm_executor import priority_for_severity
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


def _pick_pose_frames(
    items: list[FrameItem], max_frames: int, *, started_ts: float, trigger_ts: float
) -> list[Any]:
    """摔倒窗口抽样：锁住“可用起点、首次疑似倒地、触发、持续不起尾帧”。

    普通均匀抽样可能恰好漏掉姿态变化边界。这里先放四个关键锚点，再用均匀
    抽样补足剩余名额；最终按时间顺序发送。无法恢复缓冲之前的画面时，以缓冲
    中最早可用帧作为起点。
    """
    if not items:
        return []
    n = max(1, min(max_frames, len(items)))
    if n >= len(items):
        return [it.frame for it in items]

    def nearest(ts: float) -> int:
        return min(range(len(items)), key=lambda i: abs(items[i].ts - ts))

    chosen: set[int] = {0, len(items) - 1}
    for ts in (started_ts, trigger_ts):
        if ts > 0:
            chosen.add(nearest(ts))
            if len(chosen) >= n:
                break
    # 用全窗口均匀位置补足，优先取离已选点最远的候选，避免关键阶段过度集中。
    for i in range(n):
        if len(chosen) >= n:
            break
        target = round(i * (len(items) - 1) / max(1, n - 1))
        candidates = sorted(range(len(items)), key=lambda j: (abs(j - target), j))
        picked = next((j for j in candidates if j not in chosen), None)
        if picked is not None:
            chosen.add(picked)
    return [items[i].frame for i in sorted(chosen)]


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
        self.vlm_started_ts = 0.0     # VLM 提交时刻，用于统计端到端耗时
        self.vlm_elapsed_s = 0.0      # 最近一次 VLM 请求耗时（写进证据，便于延迟分解）
        self.vlm_errors = 0           # 连续 VLM 失败次数（失败升级用）
        self.vlm_skip_logged = False  # 调试跳过提示只打印一次，避免持续采样刷屏
        self.yolo_hits = 0
        self.samples = 0
        # P1 初筛状态
        self.pose_since = 0.0         # 连续"疑似倒地"的起始时刻（monotonic）
        self.pose_hits = 0            # 连续倒地帧数
        self.gate_notes: dict[str, Any] = {}   # 本次触发时姿态/人脸的判断依据，写进事件证据
        # C2 候选先行：门控通过后先发一条 candidate 事件，VLM 返回后按复核结果更新它。
        self.candidate_incident_id: str = ""  # 已发候选事件的 id（空=本轮未发）
        self.candidate_is_cached: bool = False  # 当前候选只落本地、不告警（candidate_notify=False）
        # 块①：重试对同一帧窗口重提交，不重走门控/不重发候选。
        self.retry_frames: list[Any] = []      # 首次送 VLM 的帧，重试复用
        self.retry_pending: bool = False       # 冷却到期后是否要重试同一帧窗口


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
        # C1：仅当存在 motion 模式规则且全局开关开启时才算帧差，零多余开销。
        motion_rules = [r for r in rules if r.trigger_mode == TriggerMode.MOTION]
        self.motion_rules = motion_rules
        self.ring = FrameRing(settings.ring_max_frames)
        # P1-3：预触发小图缓冲。后台线程按固定 fps 抓缩略帧，
        # 触发时用它的触发前片段 + 主 ring 的触发后片段拼窗口，解决"缓冲只有一帧"。
        self.prefetch_enabled = bool(settings.prefetch_enabled) and any(
            r.trigger_mode == TriggerMode.OBJECT and r.pre_buffer_s > 0 for r in rules
        )
        self.prefetch_fps = max(1.0, float(settings.prefetch_fps))
        self.prefetch_width = max(80, int(settings.prefetch_width))
        self.thumb_ring = FrameRing(settings.ring_max_frames)
        # 单 RTSP 连接：唯一取帧线程拥有 VideoCapture，主循环与预取共享它发布的帧。
        self._stream = (stream_factory() if stream_factory else self._default_stream())
        self._tune_stream(self._stream)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"vlm-{camera.id}")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        from ..streaming.shared import SharedFrameSource
        self._frame_source = SharedFrameSource(
            self._stream,
            thumb_ring=self.thumb_ring if self.prefetch_enabled else None,
            thumbnail=self._thumbnail,
            prefetch_enabled=self.prefetch_enabled,
            prefetch_fps=self.prefetch_fps,
            rebuild_allowed=self._stream_is_safe_to_rebuild,
            buffer_s=float(getattr(self.settings, "stream_buffer_s", 0.0) or 0.0),
            motion_enabled=bool(getattr(self.settings, "motion_enabled", False)) and bool(motion_rules),
            motion_fps=float(getattr(self.settings, "motion_fps", 4.0)),
            motion_diff_width=int(getattr(self.settings, "motion_diff_width", 160)),
            motion_threshold=max((r.motion_threshold for r in motion_rules), default=0.02),
            motion_hold_s=max((r.motion_hold_s for r in motion_rules), default=8.0),
        )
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
        return VideoStream(
            url,
            target_width=self.settings.frame_width,
            max_age_s=self.settings.stream_max_age_s,
            max_consecutive_failures=self.settings.stream_max_consecutive_failures,
            failure_burst=self.settings.stream_failure_burst,
            failure_window_s=self.settings.stream_failure_window_s,
            frozen_timeout_s=self.settings.stream_frozen_timeout_s,
        )

    def _tune_stream(self, stream: Any) -> None:
        """把健康判定参数套到任意流实现上（含测试注入的假流，缺失属性就跳过）。"""
        if stream is None:
            return
        for attr, value in (
            ("max_age_s", self.settings.stream_max_age_s),
            ("max_consecutive_failures", self.settings.stream_max_consecutive_failures),
            ("failure_burst", self.settings.stream_failure_burst),
            ("failure_window_s", self.settings.stream_failure_window_s),
            ("frozen_timeout_s", self.settings.stream_frozen_timeout_s),
        ):
            try:
                setattr(stream, attr, value)
            except Exception:  # noqa: BLE001 - 假流可能不允许赋值，忽略即可
                pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name=f"camwatch-{self.camera.id}", daemon=True
        )
        self._thread.start()
        self._frame_source.start()
        logger.info(
            "摄像头管道启动: %s (%s) prefetch=%s, RTSP连接数=1",
            self.camera.name, self.camera.pull_url, self.prefetch_enabled,
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._frame_source.stop(timeout=min(1.0, timeout))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._update_status(state=PipelineState.STOPPED, message="已停止")

    # ---------------------------------------------------------------- prefetch (P1-3)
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
        if self.prefetch_enabled and pre_buffer_s > 0:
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
        vlm_failure: bool | None = None,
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
            if vlm_failure is True:
                s.vlm_errors += 1
                s.degraded = True
            elif vlm_failure is False:
                s.degraded = False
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
                # D1：VLM 等待期间不消费新帧、不跑 YOLO，只低频轮询 future；
                # 后台共享帧源仍持续解码并更新最新帧与预取缓冲，恢复后直接取当前画面。
                self._poll_vlm(now)
                self._sync_stream_health()
                due = self._next_due(now)
                if due is None:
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
                    continue

                ts = snapshot.capture_ts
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

    # ---------------------------------------------------------------- stream health
    def _stream_health(self) -> dict[str, Any]:
        return self._frame_source.health()

    def _sync_stream_health(self) -> None:
        """把连接重建次数/原因/寿命同步到 /api/status，便于判断是否靠重连续命。"""
        health = self._stream_health()
        if not health:
            return
        with self._status_lock:
            self._status.stream_reconnects = int(health.get("reconnects", 0) or 0)
            self._status.stream_reconnect_reason = str(health.get("reconnect_reason", "") or "")
            self._status.stream_opened_age_s = float(health.get("opened_age_s", 0.0) or 0.0)
            self._status.rtsp_connections = int(health.get("rtsp_connections", 1) or 1)
            self._status.decoded_frames = int(health.get("decoded_frames", 0) or 0)
            self._status.dropped_frames = int(health.get("dropped_frames", 0) or 0)
            self._status.decoded_fps = float(health.get("decoded_fps", 0.0) or 0.0)
            self._status.last_frame_age_s = float(health.get("last_frame_age_s", 0.0) or 0.0)
            self._status.prefetch_frames = int(health.get("prefetch_frames", 0) or 0)

    def _stream_is_safe_to_rebuild(self) -> bool:
        """触发期/送 VLM 期不能断流：时序窗口正靠这条连接连续取帧，断了窗口就残缺。"""
        return not any(
            rt.state in (PipelineState.TRIGGERED, PipelineState.VLM)
            for rt in self.runtimes.values()
        )

    def _eval_interval(self, rt: RuleRuntime, now: float) -> float:
        """C1：IDLE 评估节拍。运动期/姿态累计期走高频，否则退回兜底巡检。

        - motion 模式 + 帧源有运动信号 → active_interval_s（把"发现"提速到亚秒级）；
        - 姿态门控已见倒地候选（pose_since>0）→ 强制维持高频，避免确认被切回 5s 而失败；
        - 其余（含静止倒地靠兜底巡检）→ idle_interval_s。
        """
        rule = rt.rule
        if rule.trigger_mode == TriggerMode.MOTION and self._frame_source.motion_active(now):
            return rule.active_interval_s
        if rt.pose_since > 0.0 and rule.use_pose:
            return rule.active_interval_s
        return rule.idle_interval_s

    def _next_due(self, now: float) -> float | None:
        """下一次取帧时刻 = 所有规则下一次动作时刻的最小值。

        D1：VLM 状态不参与取帧节拍（它只需要轮询 future，不需要新帧），
        全部规则都在 VLM 时返回 None，主循环转入纯轮询而不读帧。
        """
        dues: list[float] = []
        for rt in self.runtimes.values():
            rule = rt.rule
            if rt.state == PipelineState.IDLE:
                dues.append(rt.last_eval_ts + self._eval_interval(rt, now))
            elif rt.state == PipelineState.TRIGGERED:
                dues.append(rt.last_active_ts + rule.active_interval_s)
            elif rt.state == PipelineState.COOLDOWN:
                dues.append(rt.cooldown_until)
            elif rt.state == PipelineState.VLM:
                continue
            else:
                dues.append(now + 0.25)
        return min(dues) if dues else None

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
                if rt.retry_pending and rt.retry_frames:
                    # 块①：瞬态错误重试——复用同一帧窗口，不重走门控、不重发候选。
                    rt.retry_pending = False
                    self._set_rule_state(rt, PipelineState.VLM, "瞬态失败后重试同一帧窗口")
                    self._launch_vlm(rt, rt.retry_frames)
                else:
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

        # ---------------- IDLE：按本规则自己的评估节拍（C1 动态）评估
        if ts - rt.last_eval_ts + 1e-9 < self._eval_interval(rt, now):
            return
        rt.last_eval_ts = ts
        rt.samples += 1

        if rule.trigger_mode == TriggerMode.SCHEDULE:
            # 无关联物事件：巡检到点直接取当前帧送 VLM（状态翻转才告警）
            rt.window = [FrameItem(ts, frame, detections)]
            rt.trigger_ts = ts
            self._submit_vlm(rt)
            return

        # OBJECT：普通规则仍由通用 YOLO 命中关联物触发。
        # 摔倒规则例外：姿态模型本身会检出 person 和关键点，必须独立运行，
        # 否则通用 YOLO 把横躺的人误判成 dog/cat 时会漏掉整个人，姿态门控
        # 连被调用的机会都没有（2026-12-14 真实采样复现）。
        wanted = set(rule.trigger_classes)
        hits = [d for d in detections if d.class_name in wanted and d.confidence >= rule.object_min_confidence]
        pose_independent = rule.use_pose and self.pose is not None
        if not hits and not pose_independent:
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
            # hits 为空时姿态模型直接在全图检测；有通用检测框时仍用框做 ROI。
            passed, note = self._pose_gate(rt, ts, frame, hits)
            if not passed:
                self._update_status(state=PipelineState.IDLE, rule=rule.id, message=note)
                return

        if rule.use_face:
            passed, note = self._face_gate(rt, ts, frame, hits)
            if not passed:
                self._update_status(state=PipelineState.IDLE, rule=rule.id, message=note)
                return

        # D2：进入 TRIGGERED 时清掉持续确认状态，下一次巡检必须重新累计倒地时长
        rt.pose_since = 0.0
        rt.pose_hits = 0
        rt.trigger_ts = ts
        rt.last_active_ts = ts
        rt.window = self._build_window(ts, ts, rule.pre_buffer_s)
        names = ",".join(sorted({d.class_name for d in hits})) or "pose:person"
        gate = ""
        if "pose" in rt.gate_notes:
            gate = f"，姿态确认倒地({rt.gate_notes['pose'].get('score')})"
        elif "face" in rt.gate_notes:
            note = rt.gate_notes["face"]
            if note.get("gallery_empty"):
                gate = "，家人库空→见到人即陌生人"
            else:
                gate = f"，人脸确认陌生人(sim={note.get('similarity')})"
        source = (
            f"YOLO 命中关联物 [{names}]"
            if hits else "姿态模型检出 person（通用 YOLO 未命中）"
        )
        self._set_rule_state(
            rt,
            PipelineState.TRIGGERED,
            f"{source}{gate} → 采样周期 "
            f"{rule.idle_interval_s}s 切换为 {rule.active_interval_s}s",
        )
        if hits:
            rt.yolo_hits += 1
            with self._status_lock:
                self._status.yolo_hits += 1

        # C2 候选先行：门控通过即以候选态落库（不等 VLM），把首次告警延迟压到 <3s。
        # 块③：候选使用独立事件类型 xxx_candidate；candidate_notify 决定粗判是否告警。
        if rule.candidate_first:
            # 竞态修复：若上一轮候选仍悬挂（异常路径残留），先标记 superseded，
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

    # ---------------------------------------------------------------- P1 初筛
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
        candidates = [a for a in assessments if a.score >= threshold]
        if not assessments:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            return False, "检出 person，但姿态关键点不足，暂不触发"
        if not candidates:
            rt.pose_since = 0.0
            rt.pose_hits = 0
            best_reason = max(assessments, key=lambda a: a.score).reason
            return False, f"检出 person，姿态未倒地（{best_reason}，阈值 {threshold:.2f}）"

        best = max(candidates, key=lambda a: a.score)
        if rt.pose_since == 0.0:
            rt.pose_since = ts
            rt.pose_hits = 1
        else:
            rt.pose_hits += 1
        held = ts - rt.pose_since
        if held + 1e-9 < rule.pose_confirm_s:
            return False, (
                f"姿态疑似倒地，持续确认 {held:.1f}/{rule.pose_confirm_s:.1f}s（{best.reason}）"
            )

        rt.gate_notes["pose"] = {
            **best.as_dict(),
            "started_ts": rt.pose_since,
            "held_s": round(held, 2),
            "frames": rt.pose_hits,
            "persons": len(assessments),
            "fall_candidates": len(candidates),
        }
        # D2：放行后清零，下一次巡检必须重新累计"持续倒地"，不能一劳永逸
        rt.pose_since = 0.0
        rt.pose_hits = 0
        return True, ""

    def _face_gate(
        self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
    ) -> tuple[bool, str]:
        """人脸比对：任一检测到的人脸"确认是陌生人"就放行；家人、没脸都跳过。

        D4：阈值来源统一为规则级 rule.face_threshold，直接传给识别器，
        避免"识别器用全局阈值判 known、门控用规则阈值判放行"的语义耦合。
        D5：per_face 逐脸判断，家人 + 陌生人同框不再被"最像家人的那张脸"掩盖。
        D3：组件不可用时 deps 会把 self.face 置 None，这里退回 P0 纯 VLM 判断。
        家人库空：rule.face_empty_as_stranger=True（默认）时把检出人脸视为陌生人并放行，
        关掉则退回旧的"库空跳过"保守行为。
        """
        rule = rt.rule
        if self.face is None:
            return True, ""
        boxes = [d.bbox for d in hits]
        try:
            fa = self.face.recognize(frame, boxes=boxes, threshold=rule.face_threshold)
        except TypeError:  # 兼容不接受 threshold 的自定义/旧组件
            try:
                fa = self.face.recognize(frame, boxes=boxes)
            except Exception as exc:  # noqa: BLE001
                self._update_status(error=f"人脸比对失败: {exc}")
                return True, ""
        except Exception as exc:  # noqa: BLE001
            self._update_status(error=f"人脸比对失败: {exc}")
            return True, ""

        if fa.faces == 0:
            return False, "检出 person，但未检出人脸，跳过（背对/低头时不误报）"
        if getattr(fa, "gallery_size", 1) == 0:
            # 家人库为空：由开关决定"见到人就当陌生人"还是沿用旧的库空跳过。
            # 默认 face_empty_as_stranger=True，库空且检出人脸即放行触发；
            # 关掉则退回"无法确认身份，跳过"的保守行为（老版本语义）。
            if getattr(rule, "face_empty_as_stranger", True):
                rt.gate_notes["face"] = {
                    **fa.as_dict(),
                    "threshold": rule.face_threshold,
                    "gallery_empty": True,
                    "empty_policy": "stranger",
                }
                return True, ""
            return False, f"家人库为空，无法确认身份，跳过：{fa.reason}"

        per_face = getattr(fa, "per_face", None) or []
        if per_face:
            strangers = [p for p in per_face if not p.get("known")]
            if strangers:
                pick = min(strangers, key=lambda p: float(p.get("similarity", 0.0)))
                rt.gate_notes["face"] = {
                    **fa.as_dict(),
                    "threshold": rule.face_threshold,
                    "stranger": pick,
                    "faces_evaluated": len(per_face),
                }
                return True, ""
            names = "、".join(sorted({str(p.get("best_name") or "") for p in per_face}))
            return False, f"人脸库命中家人 {names}（{len(per_face)} 张脸），不告警"

        # 兼容未提供 per_face 的组件：仍以规则级阈值为唯一判据
        similarity = float(fa.similarity)
        if similarity <= 0.0:
            return False, f"家人库为空或人脸不可比对，跳过：{fa.reason}"
        if similarity >= rule.face_threshold:
            return False, f"人脸库命中家人 {fa.best_name or ''}（sim={similarity:.2f}），不告警"
        rt.gate_notes["face"] = {**fa.as_dict(), "threshold": rule.face_threshold}
        return True, ""

    # ---------------------------------------------------------------- VLM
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
        self._set_rule_state(rt, PipelineState.VLM, f"送 VLM 判定（{len(frames)} 帧）")
        self._launch_vlm(rt, frames)

    def _launch_vlm(self, rt: RuleRuntime, frames: list[Any]) -> None:
        """把一批帧提交给 VLM（首次与重试共用）。"""
        rule = rt.rule
        rt.vlm_started_ts = time.monotonic()
        # C3：全局队列按 severity 定优先级（摔倒/漏水 > 陌生人 > 宠物）。
        # StubVlm/VlmClient 不接受 priority，统一由 _submit_vlm_kwargs 生成安全参数。
        submit_kwargs = dict(
            verdict_key=rule.verdict_key,
            verdict_value=rule.verdict_value,
            confidence_key=rule.confidence_key,
            confidence_threshold=rule.confidence_threshold,
        )
        if hasattr(self.vlm, "stats"):  # GlobalVlmExecutor 才支持 priority
            submit_kwargs["priority"] = priority_for_severity(rule.severity)
        try:
            rt.vlm_future = self._executor.submit(
                self.vlm.analyze,
                frames,
                rule.vlm_prompt,
                rule.vlm_schema,
                **submit_kwargs,
            )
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
            rt.vlm_elapsed_s = max(0.0, now - rt.vlm_started_ts)
            with self._status_lock:
                self._status.vlm_calls += 1
            self._finish_vlm(rt, verdict)

    def _finish_vlm(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        """D7/D8：区分"VLM 失败 / 命中 / 未命中"三种结果。

        失败：短重试冷却（不入长冷却），累计失败次数并在 /api/status 打降级标记；
        命中：按规则冷却，防重复告警；
        未命中：立即回到巡检，不做任何冷却（冷却期是完全不评估的硬静默窗）。
        """
        rule = rt.rule
        now = time.monotonic()
        if verdict.error:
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
                rt.cooldown_until = now + retry_s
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
        if rt.candidate_incident_id:
            # C2：先发的候选事件按 VLM 复核结果更新，不再新建事件（避免重复告警）。
            hit = self._reconcile_candidate(rt, verdict)
            rt.candidate_incident_id = ""
        else:
            hit = self._handle_verdict(rt, verdict)
        if hit:
            rt.cooldown_until = now + rule.cooldown_s
            self._set_rule_state(
                rt, PipelineState.COOLDOWN,
                f"判定命中 conf={verdict.confidence:.2f}，冷却 {rule.cooldown_s}s"
                + ("（候选已升级 confirmed）" if rule.candidate_first else ""),
            )
        else:
            rt.cooldown_until = now
            self._set_rule_state(
                rt, PipelineState.IDLE,
                f"判定未命中 conf={verdict.confidence:.2f}，回到巡检（不冷却）"
                + ("（候选标记 false_positive）" if rule.candidate_first else ""),
            )

    def _hard_fail_vlm(self, rt: RuleRuntime, verdict: VlmVerdict) -> None:
        """块①：确定性错误或重试耗尽——判失败并体面收尾，不再重试。

        - 候选事件（若已发）标记 failed，杜绝 pending 永久悬挂；
        - 清掉重试状态，回巡检；下一次事件仍可正常触发（不永久静默）。
        """
        rule = rt.rule
        now = time.monotonic()
        rt.retry_pending = False
        rt.retry_frames = []
        with self._status_lock:
            self._status.vlm_hard_failures += 1
        # 候选先行时：已发的候选无法被复核，标记 failed（通知不撤回，但库里如实记录）。
        if rt.candidate_incident_id:
            self.db.update_incident_review(
                rt.candidate_incident_id, ReviewStatus.FAILED.value,
                verdict={"error": verdict.error, "error_class": verdict.error_class},
            )
            rt.candidate_incident_id = ""
            rt.candidate_is_cached = False
        rt.cooldown_until = now
        self._set_rule_state(
            rt, PipelineState.IDLE,
            f"VLM 失败且不可重试（{verdict.error_class or 'unknown'}）：{verdict.error[:80]}，回巡检",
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

    # ---------------------------------------------------------------- emit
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
        if rule.save_evidence and rt.window:
            frame_path, evidence_frame = self._save_evidence(rt, incident_type)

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
                # D6：按帧来源标记统计，不再用 "ts <= trigger_ts" 猜来源
                # （那样会把主 ring 的触发帧误算成预取帧，使验收指标假阳性满足）
                "window_prefetch_frames": sum(1 for it in rt.window if it.source == "prefetch"),
                "window_main_frames": sum(1 for it in rt.window if it.source != "prefetch"),
                # A2/§9 延迟分解：VLM 单次耗时与门控溯源
                "vlm_elapsed_s": round(rt.vlm_elapsed_s, 3),
                # D15：上下文预算裁剪后的实际输入帧数，便于回看"VLM 到底看了几帧"
                "vlm_frames_used": verdict.frames_used,
                "vlm_frames_dropped": verdict.frames_dropped,
                "yolo_hits": rt.yolo_hits,
                # P1：姿态/人脸的初筛依据，便于事后回看"为什么这条被判为事件"
                "gates": dict(rt.gate_notes),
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

    def _save_evidence(self, rt: RuleRuntime, incident_type: str) -> tuple[str, dict[str, Any]]:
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
                "after_trigger_s": round(max(0.0, item.ts - rt.trigger_ts), 3),
                "pose_score": None if best_assess is None else round(best_assess.score, 3),
                "pose": None if best_assess is None else best_assess.as_dict(),
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("证据帧保存失败: %s", exc)
            return "", {}