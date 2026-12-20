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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..db import Database
from ..models import (
    Camera, CameraStatus, EventRule, Incident, PipelineState, ReviewStatus, TriggerMode, now_iso,
)
from ..rule_specs import (
    stranger_confirmed_prompt, stranger_uncertain_prompt, strip_stranger_misleading,
)
from ..vision.detector import Detector
from ..vision.identity import IdentityDecision, IdentityTracker
from ..timeutil import mono_to_local_iso
from ..vision.vlm import VlmAnalyzer, VlmVerdict, classify_vlm_error, trim_frames
from ..vision.vlm_executor import priority_for_severity
from .ring import FrameItem, FrameRing

logger = logging.getLogger(__name__)


@dataclass
class _EvidenceSnapshot:
    """P5：证据保存移出主循环时冻结的规则/窗口快照。

    rt.window 会在下一轮触发时被覆盖，后台任务不能直接持有 RuleRuntime。
    """
    rule: Any
    window: list[FrameItem]
    trigger_ts: float


def _strip_local_paths(value: Any) -> Any:
    """事件证据里不写本机绝对路径：家人参考照的 path 只保留文件名。

    evidence 会经 /api/incidents 暴露给前端/调用方，写全路径既泄露目录结构，
    换机器后也完全无意义；门控内部仍用完整 path 读图，互不影响。
    """
    if isinstance(value, dict):
        return {
            k: (Path(str(v)).name if k == "path" and isinstance(v, str) and v
                else _strip_local_paths(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_strip_local_paths(v) for v in value]
    return value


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


def resolve_track_enabled(camera: Any, settings: Any) -> bool:
    """跨帧身份跟踪开关的最终取值：单路覆盖优先，全局默认兜底。

    三态与默认不开：
      - camera.track_enabled is None → 沿用全局（Web UI 默认选项）；
      - camera.track_enabled is True / False → 本路强制开 / 关，忽略全局。
    默认不开由两层默认共同保证：Camera.track_enabled 默认 None，
    且 Settings.track_enabled 默认 False（CAMWATCH_TRACK_ENABLED=0）。
    例：全局=0、大门=None → 关；全局=0、大门=True → 开；全局=1、客厅=False → 关。
    这样 ``CAMWATCH_TRACK_ENABLED`` 仍是全局默认值，但可在单路「高级配置」里覆盖。
    """
    override = getattr(camera, "track_enabled", None)
    return bool(getattr(settings, "track_enabled", False) if override is None else override)


class RuleRuntime:
    """单个事件规则在单个摄像头上的运行时状态。"""

    def __init__(self, rule: EventRule) -> None:
        self.rule = rule
        self.state = PipelineState.IDLE
        self.last_eval_ts = 0.0       # 上次巡检评估（monotonic）
        self.last_active_ts = 0.0     # 上次加密采样
        self.trigger_ts = 0.0
        self.cooldown_until = 0.0       # 单调时钟截止（同一进程内判断用，time.monotonic）
        self.cooldown_until_wall = 0.0  # 墙上时钟截止（跨 worker 重建/进程重启迁移用，time.time）
        self.window: list[FrameItem] = []
        self.last_verdict: bool | None = None   # schedule 模式状态翻转用
        self.vlm_future: Future[VlmVerdict] | None = None
        self.vlm_started_ts = 0.0     # VLM 提交时刻，用于统计端到端耗时
        self.vlm_elapsed_s = 0.0      # 最近一次 VLM 端到端耗时（写进证据，便于延迟分解）
        self.vlm_queue_wait_s = 0.0   # P4：其中排队等待部分
        self.vlm_inference_s = 0.0    # P4：其中模型推理部分
        self.vlm_frames_sent = 0      # 本轮实际提交给 VLM 的帧数（预算裁剪后）
        # schedule 无变化门控：上一轮送检帧的缩略灰度 + 上次真正送检时刻
        self.last_schedule_thumb: Any = None
        self.last_schedule_check_ts = 0.0
        self.vlm_errors = 0           # 连续 VLM 失败次数（失败升级用）
        self.vlm_skip_logged = False  # 调试跳过提示只打印一次，避免持续采样刷屏
        self.yolo_hits = 0
        self.samples = 0
        # P1 初筛状态
        self.pose_since = 0.0         # 连续"疑似倒地"的起始时刻（monotonic）
        self.pose_hits = 0            # 连续倒地帧数
        # P3：人脸"确认陌生人"的跨帧投票时间戳（monotonic），避免单帧远景误判
        self.face_votes: list[float] = []
        self.face_decision: str = ""    # 最近一次人脸判定：stranger/known/uncertain/skip
        self.gate_notes: dict[str, Any] = {}   # 本次触发时姿态/人脸的判断依据，写进事件证据
        # C2 候选先行：门控通过后先发一条 candidate 事件，VLM 返回后按复核结果更新它。
        self.candidate_incident_id: str = ""  # 已发候选事件的 id（空=本轮未发）
        self.candidate_is_cached: bool = False  # 当前候选只落本地、不告警（candidate_notify=False）
        # 块①：重试对同一帧窗口重提交，不重走门控/不重发候选。
        self.retry_frames: list[Any] = []      # 首次送 VLM 的帧，重试复用
        self.retry_pending: bool = False       # 冷却到期后是否要重试同一帧窗口
        # D1：本轮触发对应的事件录像句柄（门控通过即开始录，事件落库后绑定 incident id）
        self.recording: Any = None
        # 全局 VLM 队列繁忙属于跨摄像头资源竞争，不是本摄像头的事件冷却。
        # 单独记录等待截止，保留事件窗口重试，避免 A 的请求让 B 进入 COOLDOWN。
        self.resource_wait_until: float = 0.0
        # VLM 失败降级（仅 use_pose）：本规则是否处于"以姿态判定代替 VLM"状态。
        # per-rule 存在，全局 degraded 只是前端展示标志，不能拿它做降级判定。
        self.vlm_degraded: bool = False
        self.probe_pending: bool = False    # 冷却到期后是否要探测 VLM 是否恢复
        self.probe_inflight: bool = False   # 当前在途的 VLM 调用是不是一次降级探测
        self.fallback_incident_id: str = "" # 降级告警事件 id，探测成功后复核它而非重复告警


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
        recorder: Any = None,
    ) -> None:
        self.camera = camera
        self.settings = settings
        self.db = db
        self.detector = detector
        self.vlm = vlm
        self.pose = pose
        self.face = face
        self.on_incident = on_incident
        # D1：事件触发录像管理器（None=不录制，兼容旧测试与手写 worker）
        self.recorder = recorder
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
        # P5：证据保存（摔倒会逐帧重跑姿态）改到单线程后台执行，不阻塞主循环
        self._evidence_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"evidence-{camera.id}"
        )
        self._last_keepalive_ts = 0.0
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
        # 阶段1：每摄像头一个身份跟踪器（跨本摄像头规则共享，按 track_id 隔离，绝不跨摄像头）。
        # track_enabled=0 时构造出来但不会被门控调用，零开销、行为完全等同旧版。
        self.identity = IdentityTracker(
            min_px=getattr(settings, "track_anchor_min_px", 96.0),
            min_det=getattr(settings, "track_anchor_min_det", 0.6),
            top_k=int(getattr(settings, "track_anchor_top_k", 3)),
            max_age_s=float(getattr(settings, "track_max_age_s", 3.0)),
            grace_s=float(getattr(settings, "track_grace_s", 2.0)),
        )
        self.track_enabled = resolve_track_enabled(self.camera, settings)
        # 阶段1：跟踪检测器必须每路独立——ByteTrack 的 persist 状态在模型实例内，
        # 全局共享会导致 camera 间 track_id 串号。注入的 detector 若自带 track()（如
        # StubDetector）则复用；否则用相同模型参数另建一个独立实例（仅开启时创建）。
        self._track_detector: Any = None
        if self.track_enabled:
            if detector is not None and hasattr(detector, "track"):
                self._track_detector = detector
            else:
                try:
                    from ..vision.detector import YoloDetector
                    self._track_detector = YoloDetector(
                        settings.yolo_model, settings.yolo_conf, settings.yolo_iou, settings.yolo_device,
                    )
                except Exception as exc:  # noqa: BLE001 - 建跟踪实例失败则退回普通 detect()
                    logger.warning("摄像头 %s 跟踪检测器创建失败，退回 detect(): %s",
                                   camera.name, exc)
                    self._track_detector = None
        self._status_lock = threading.Lock()
        # 冷却字段同时被主循环与 API（手动重置）访问，用可重入锁保证组合操作原子性。
        self._cooldown_lock = threading.RLock()
        # VLM 降级探测的全局节流：一个摄像头下多个规则共享一个探测节拍，
        # 避免 VLM 持续不可用时 N 个规则各探一次把失败调用放大 N 倍。
        self._last_probe_ts = 0.0
        self._probe_lock = threading.Lock()
        self._status = CameraStatus(
            camera_id=camera.id,
            camera_name=camera.name,
            state=PipelineState.CONNECTING,
            # P5：per-rule 状态数组从启动就有全量条目，不必等第一次状态切换
            rules=[
                {
                    "rule_id": r.id,
                    "rule_name": r.name,
                    "state": PipelineState.CONNECTING.value,
                    "message": "等待启动",
                    "vlm_inflight": 0,
                    "cooldown_until_wall": 0.0,
                    "updated_at": time.time(),
                }
                for r in rules
            ],
        )

    # ---------------------------------------------------------------- setup
    def _stream_max_age_s(self) -> float:
        """连接寿命按摄像头独立配置。

        老摄像头/假对象若没有 stream_max_age_s 字段，回退到全局 settings（兼容旧行为）；
        真实 Camera 模型该字段默认 0（关闭周期重建），所以库里没有此字段的摄像头读到的是 0。
        """
        value = getattr(self.camera, "stream_max_age_s", None)
        if value is None:
            return float(self.settings.stream_max_age_s)
        return float(value)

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
            max_age_s=self._stream_max_age_s(),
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
            ("max_age_s", self._stream_max_age_s()),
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
        # 跨进程恢复：开关开启时，启动前从库里读回未到期冷却并合并进 runtimes。
        # 与 supervisor 在重建时做的内存迁移用 max 合并，二者不冲突（冷启动只有库、热重建两路值相同）。
        if self._cooldown_persist_enabled():
            try:
                saved = {
                    rid: {"wall": wall, "mono_remaining": wall - time.time()}
                    for rid, wall in self.db.get_cooldowns(self.camera.id).items()
                }
                n = self.restore_cooldowns(saved)
                if n:
                    logger.info("从库恢复冷却 camera=%s rules=%d", self.camera.name, n)
            except Exception:  # noqa: BLE001 - 恢复失败不应阻止启动
                logger.warning("冷却恢复失败 camera=%s", self.camera.id, exc_info=True)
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
        # 证据后台任务写库需要 db 仍可用，因此先等它收尾再关库
        self._evidence_executor.shutdown(wait=True, cancel_futures=False)
        # D1：停止该摄像头进行中的事件录像（已绑定事件的片段仍会正常收尾）
        if self.recorder is not None:
            try:
                self.recorder.cancel_camera(self.camera.id)
            except Exception:  # noqa: BLE001
                pass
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

    def latest_frame(self) -> Any | None:
        """返回共享帧源当前的最新帧（numpy BGR 数组），用于实时监控。

        直接复用唯一取帧线程发布的帧，不新建 RTSP 连接。摄像头未启动、
        流尚未出帧或帧已过期时返回 None（调用方据此提示"等待画面"）。
        """
        src = getattr(self, "_frame_source", None)
        if src is None:
            return None
        try:
            snap = src.latest()
        except Exception:  # noqa: BLE001 - 监控取帧不应影响管道
            return None
        return snap.frame if snap is not None else None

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
                # P0 修复（2026-12-17）：IDLE 巡检走的是 _update_status，过去只有
                # _set_rule_state 会写 rules[]，导致状态数组永远停在
                # "connecting / 等待启动"。凡是带 rule 的状态更新都同步 per-rule 条目。
                self._sync_rule_entry_locked(rule, state, message)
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
                # 不再刷新 last_sample_ts：该字段语义是"最近一次取帧"，
                # 过去被 VLM 完成事件覆写，导致采样心跳时间不可信。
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

    def _sync_rule_entry_locked(
        self, rule_id: str, state: PipelineState | None, message: str | None
    ) -> None:
        """在 _status_lock 内同步 per-rule 状态条目（_update_status / _set_rule_state 共用）。

        cooldown_until_wall 从 runtime 读取：调用方都是先 _set_cooldown/_clear_cooldown
        再更新状态，因此这里拿到的就是前端倒计时该用的最新墙上截止。
        """
        rt = self.runtimes.get(rule_id)
        entry = next(
            (x for x in self._status.rules if x.get("rule_id") == rule_id), None
        )
        if entry is None:
            entry = {
                "rule_id": rule_id,
                "rule_name": rt.rule.name if rt is not None else rule_id,
                "state": PipelineState.CONNECTING.value,
                "message": "等待启动",
                "vlm_inflight": 0,
                "cooldown_until_wall": 0.0,
            }
            self._status.rules.append(entry)
        if state is not None:
            entry["state"] = state.value
            entry["vlm_inflight"] = 1 if state == PipelineState.VLM else 0
        if message is not None:
            entry["message"] = message
        if rt is not None:
            # 前端按此墙上截止时间自行倒计时，不再依赖后端周期性刷新文案。
            entry["cooldown_until_wall"] = rt.cooldown_until_wall
        entry["updated_at"] = time.time()

    def _set_rule_state(self, rt: RuleRuntime, state: PipelineState, message: str) -> None:
        rt.state = state
        text = f"[{rt.rule.name}] {message}"
        # per-rule 状态数组由 _update_status 统一同步（见 _sync_rule_entry_locked）
        self._update_status(state=state, rule=rt.rule.id, message=text, error="")

    # ---------------------------------------------------------------- cooldown
    # 冷却用两种时钟表示，各司其职：
    #   - cooldown_until       单调时钟（monotonic），进程内运行判断用，不受系统调时影响；
    #   - cooldown_until_wall  墙上时间（time.time()），用于跨 worker 重建 / 进程重启迁移。
    # 每次进入冷却两个都设，并无条件写库（记录完整）；是否"使用"库记录由启动时的
    # 全局开关 cooldown_persist 决定（见 start()）。写与用解耦，开关切换不丢历史记录。
    def _cooldown_persist_enabled(self) -> bool:
        """启动时是否使用库里的冷却记录（只控制读取，不控制写入）。"""
        return bool(getattr(self.settings, "cooldown_persist", False))

    def _set_cooldown(
        self, rt: RuleRuntime, seconds: float, *, now: float | None = None,
        persist: bool | None = None,
    ) -> None:
        """进入冷却：同时设单调截止与墙上截止，并无条件写库（记录完整）。

        写库与全局开关无关：开关只决定启动时是否"使用"库记录（start() 里判断）。
        这样先以开关=0 记录、后改开关=1 重启，之前的冷却也能被恢复。
        persist=False 仅用于瞬态短重试（重试帧在内存、跨进程恢复无意义），跳过写库。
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

    # ---------------------------------------------------------------- main loop
    def _loop(self) -> None:
        logger.info("worker loop 开始: %s, rules=%s", self.camera.id, list(self.runtimes))
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                # 冷却到期不能依赖新帧：断流/无新帧时 _next_due 虽已到点，主循环却在
                # 取帧前 continue，规则会一直停在 COOLDOWN。每轮先独立推进普通冷却，
                # 保证静默期按墙上/单调时间准确结束；重试与降级探测仍由原分支处理。
                self._expire_cooldowns(now)
                # D1：VLM 等待期间不消费新帧、不跑 YOLO，只低频轮询 future；
                # 后台共享帧源仍持续解码并更新最新帧与预取缓冲，恢复后直接取当前画面。
                self._poll_vlm(now)
                self._sync_stream_health()
                due = self._next_due(now)
                if due is None:
                    # P5：全部规则都在 VLM 时不再驱动分析节拍（D1 语义不变），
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
                    continue

                ts = snapshot.capture_ts
                # 阶段1：跟踪开启时走独立实例的 track() 拿 track_id；失败回退 detect()。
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

    def _keepalive_frame(self, now: float) -> None:
        """VLM 期间低频续帧：只入 ring，不跑 YOLO、不计 samples_total。"""
        interval = float(getattr(self.settings, "vlm_keepalive_interval_s", 0.0) or 0.0)
        if interval <= 0 or now - self._last_keepalive_ts < interval:
            return
        snapshot = self._frame_source.latest()
        if snapshot is None:
            return
        self._last_keepalive_ts = now
        self.ring.add(snapshot.capture_ts, snapshot.frame, [])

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
            # P1：延迟队列瞬时深度/高水位/容量同步到 /api/status
            self._status.delay_queue = {
                k: health.get(k, 0)
                for k in (
                    "delay_queue_len", "delay_queue_cap", "delay_queue_high_water",
                    "delay_queue_fill_pct", "delay_queue_dropped", "buffer_s",
                )
            }

    def _stream_is_safe_to_rebuild(self) -> bool:
        """触发期不能断流：时序窗口正靠这条连接连续取帧，断了窗口就残缺。

        P5：VLM 期不再拦截——窗口帧已锁定在内存里，此时重建流不会破坏证据，
        否则一次 100s 的慢 VLM 会让连接 100s 无法自愈。
        """
        return not any(
            rt.state == PipelineState.TRIGGERED for rt in self.runtimes.values()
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
                active_due = rt.last_active_ts + rule.active_interval_s
                dues.append(min(active_due, rt.resource_wait_until)
                            if rt.resource_wait_until > 0.0 else active_due)
            elif rt.state == PipelineState.COOLDOWN:
                dues.append(rt.cooldown_until)
            elif rt.state == PipelineState.VLM:
                continue
            else:
                dues.append(now + 0.25)
        return min(dues) if dues else None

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
        except Exception:  # noqa: BLE001 - 假帧/依赖缺失时退回"每轮都送检"的旧行为
            return None

    def _schedule_unchanged(self, rt: RuleRuntime, frame: Any, now: float) -> bool:
        """schedule 长周期规则：画面无变化则跳过本轮 VLM（保留最大复核间隔兜底）。

        只对 idle_interval_s >= schedule_gate_min_interval_s 的规则生效，
        短间隔快照类规则（含测试桩）行为完全不变。静止画面下状态不可能翻转，
        跳过 VLM 不会漏掉状态变化；渐变类事件由 schedule_max_interval_s 强制复核。
        """
        rule = rt.rule
        if rule.idle_interval_s < float(getattr(self.settings, "schedule_gate_min_interval_s", 60)):
            return False
        threshold = float(getattr(self.settings, "schedule_change_threshold", 0.0))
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
        if changed:
            rt.last_schedule_check_ts = now
            return False
        max_interval = float(getattr(self.settings, "schedule_max_interval_s", 600.0))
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

        if rt.resource_wait_until > now:
            return  # 等待全局 VLM 资源；保留窗口，不取新帧、不进入事件冷却
        if rt.state == PipelineState.TRIGGERED and rt.resource_wait_until > 0.0:
            # 正常情况下由 _expire_cooldowns() 先行发起重试；兜底处理直接步进到期的情形。
            rt.resource_wait_until = 0.0
            rt.retry_pending = False
            self._set_rule_state(rt, PipelineState.VLM, "VLM 资源可用，重试原事件窗口")
            self._launch_vlm(rt, rt.retry_frames)
            return

        if rt.state == PipelineState.COOLDOWN:
            if now >= rt.cooldown_until:
                if rt.probe_pending and rt.vlm_degraded:
                    # 降级态恢复探测：全局节流，避免多规则同时把失败的 VLM 调用放大 N 倍。
                    self._start_probe(rt, now)
                elif rt.retry_pending and rt.retry_frames:
                    # 块①：瞬态错误重试——复用同一帧窗口，不重走门控、不重发候选。
                    rt.retry_pending = False
                    self._set_rule_state(rt, PipelineState.VLM, "瞬态失败后重试同一帧窗口")
                    self._launch_vlm(rt, rt.retry_frames)
                else:
                    rt.state = PipelineState.IDLE
                    rt.last_eval_ts = now
                    self._clear_cooldown(rt)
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
            # 无关联物事件：巡检到点取当前帧送 VLM（状态翻转才告警）。
            # 长周期规则先做无变化门控，静止画面不再无条件周期调用 VLM。
            if self._schedule_unchanged(rt, frame, now):
                self._update_status(
                    state=PipelineState.IDLE, rule=rule.id,
                    message=f"定时巡检 {rule.idle_interval_s:.0f}s/帧，画面无变化，跳过本轮 VLM 判定",
                )
                return
            rt.window = [FrameItem(ts, frame, detections)]
            rt.trigger_ts = ts
            self._start_recording(rt, ts)
            self._submit_vlm(rt)
            return

        # OBJECT：普通规则仍由通用 YOLO 命中关联物触发。
        # 摔倒规则例外：姿态模型本身会检出 person 和关键点，必须独立运行，
        # 否则通用 YOLO 把横躺的人误判成 dog/cat 时会漏掉整个人，姿态门控
        # 连被调用的机会都没有（2026-12-14 真实采样复现）。
        wanted = set(rule.trigger_classes)
        hits = [d for d in detections if d.class_name in wanted and d.confidence >= rule.object_min_confidence]
        pose_independent = rule.use_pose and self.pose is not None
        # P3：人脸初筛同样不依赖通用 YOLO person 框。insightface 自带人脸检测，
        # 人远/背对/倒地导致 YOLO 漏检 person 时，仍可在全图直接检出人脸。
        # CAMWATCH_FACE_INDEPENDENT=0 可关掉这层兜底，画面无人时省掉全图检测。
        face_independent = (
            rule.use_face and self.face is not None
            and bool(getattr(self.settings, "face_independent", True))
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
            # P3：不确定带 + 跨帧投票在门控外层生效；_face_gate 保持单次判定语义。
            # 组件不可用（D3 退回 P0 纯 VLM）时不参与投票，避免把整条链卡死。
            # 两条路线明确分层（2026-12-17）：
            #   - face_authoritative=True（现场）：人脸是最终裁决，三档都不调 VLM；
            #     跨帧投票照样生效（人脸侧的多帧确认，压住远景单帧误判）；
            #     不确定带由 _face_vote_step 直接拦截，不产生"放行 VLM"的误导日志。
            #   - face_authoritative=False：不确定带才交 VLM 参考照仲裁（_finish_vlm
            #     对未命中加冷却，避免同一张脸反复占用全局单并发队列）。
            voted, vote_note = (True, "") if self.face is None else self._face_vote_step(
                rt, ts, passed, vlm_arbitration=self._face_vlm_arbitration(rt)
            )
            if not passed or not voted:
                self._update_status(
                    state=PipelineState.IDLE, rule=rule.id,
                    message=note if not passed else vote_note,
                )
                return

        # D2：进入 TRIGGERED 时清掉持续确认状态，下一次巡检必须重新累计倒地时长
        rt.pose_since = 0.0
        rt.pose_hits = 0
        # P4：候选事件在门控通过时立即落库，不能带上一轮的 VLM 耗时残留
        rt.vlm_elapsed_s = 0.0
        rt.vlm_queue_wait_s = 0.0
        rt.vlm_inference_s = 0.0
        rt.trigger_ts = ts
        rt.last_active_ts = ts
        rt.window = self._build_window(ts, ts, rule.pre_buffer_s)
        # D1：门控通过即开始录像（不等 VLM 判定：事发到落库可达 15–120s）
        self._start_recording(rt, ts)
        # 以人脸为准：人脸判 stranger 后不调用 VLM，直接落库告警（跳过候选先行流程，
        # 因为候选先行是为"等 VLM 复核"设计的，这里没有 VLM 复核可等）。
        if (
            rule.use_face
            and self.face is not None
            and bool(getattr(rule, "face_authoritative", False))
            and rt.face_decision == "stranger"
        ):
            self._emit_face_authoritative(rt, now)
            return
        names = ",".join(sorted({d.class_name for d in hits})) or "pose:person"
        gate = ""
        if "pose" in rt.gate_notes:
            gate = f"，姿态确认倒地({rt.gate_notes['pose'].get('score')})"
        elif "face" in rt.gate_notes:
            note = rt.gate_notes["face"]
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
            unmatched = [p for p in per_face if not p.get("known")]
            strangers = [p for p in unmatched if float(p.get("similarity", 0.0)) < ceiling]
            uncertain = [p for p in unmatched if float(p.get("similarity", 0.0)) >= ceiling]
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
                stranger_detail = "、".join(
                    f"最像家人={p.get('best_name') or '未知'}(sim={float(p.get('similarity', 0.0)):.2f})"
                    for p in strangers
                )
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
                detail = "、".join(
                    f"最像家人={p.get('best_name') or '未知'}(sim={float(p.get('similarity', 0.0)):.2f})"
                    for p in uncertain
                )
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
            details = "、".join(
                f"最像家人={p.get('best_name') or '未知'}(sim={float(p.get('similarity', 0.0)):.2f})"
                for p in per_face
            )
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

    # ---------------------------------------------------------------- VLM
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
        gates = ",".join(k for k in rt.gate_notes if k) or "(无)"
        # P3：人脸门控与 VLM 结论是否一致，直接落到日志与证据，便于定位"谁判错了"
        face_stranger = face_note.get("_decision") == "stranger"
        agreement = (
            "一致" if face_stranger == verdict.is_event else "不一致"
        ) if face_note else "无人脸门控"
        rt.gate_notes["_face_vlm_agreement"] = agreement
        # 姿态门控的判定依据此前只在 /api/status 内存态里，事后无法从日志回答
        # "为什么这轮要调 VLM"。这里把分数/角度/持续时长一并落到最终判定日志。
        pose_note = rt.gate_notes.get("pose") or {}
        pose_text = ""
        if pose_note:
            angle = pose_note.get("angle_deg")
            angle_text = "N/A" if angle is None else f"{float(angle):.0f}"
            pose_text = (
                f"；姿态门控依据=score={pose_note.get('score')}，躯干={angle_text}°，"
                f"宽高比={pose_note.get('aspect')}，髋高={pose_note.get('hip_rel')}，"
                f"有效关键点={pose_note.get('keypoints_ok')}，"
                f"持续={pose_note.get('held_s')}s/{pose_note.get('frames')}帧，"
                f"剔除证据不足={pose_note.get('rejected_unreliable', 0)}"
            )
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

    # ---------------------------------------------------------------- emit
    def _start_recording(self, rt: RuleRuntime, trigger_ts: float) -> None:
        """D1：门控通过/定时规则提交时启动事件录像；任何失败都不影响主链路。"""
        if self.recorder is None:
            return
        pre_s = float(getattr(self.settings, "clip_pre_s", 5.0) or 0.0)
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
        # D1/D2：把本轮门控通过时启动的录像绑定到事件（编码完成后改名并回填 clip_path）
        if self.recorder is not None and rt.recording is not None:
            try:
                self.recorder.bind(rt.recording, incident.id)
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