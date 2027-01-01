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
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from ..config import Settings
from ..models import Camera, CameraStatus, EventRule, Incident, PipelineState, TriggerMode
from ..sensors import restore_rule_sensors
from ..storage import Storage
from ..vision.detector import Detector
from ..vision.identity import IdentityTracker
from ..vision.vlm import VlmAnalyzer
from ..zones import load_camera_zones, restore_rule_verdicts
from .ring import FrameItem, FrameRing

logger = logging.getLogger(__name__)

from ._worker_common import (  # noqa: E402
    RuleRuntime,
    _EvidenceSnapshot,
    _pick_frames,
    _pick_pose_frames,
    _strip_local_paths,
    resolve_track_enabled,
)
from .worker_parts._evidence import EvidenceMixin  # noqa: E402
from .worker_parts._gate import GateMixin  # noqa: E402
from .worker_parts._schedule import ScheduleMixin  # noqa: E402
from .worker_parts._stream import StreamMixin  # noqa: E402
from .worker_parts._vlm import VlmMixin  # noqa: E402

__all__ = [
    "CameraWorker", "RuleRuntime", "_EvidenceSnapshot", "_strip_local_paths",
    "_pick_frames", "_pick_pose_frames", "resolve_track_enabled", "logger",
]

class CameraWorker(StreamMixin, ScheduleMixin, GateMixin, VlmMixin, EvidenceMixin):
    """一个摄像头一个 worker：共享流/一次推理/帧缓冲，按规则状态机采样。

    业务方法由 worker_parts/ 的各个 mixin 提供；本类保留构造、生命周期与
    状态查询方法。所有 mixin 共享同一个实例（self），直接通过 self.<协作方法> 调用。
    """

    def __init__(
        self,
        camera: Camera,
        rules: list[EventRule],
        settings: Settings,
        db: Storage,
        detector: Detector | None,
        vlm: VlmAnalyzer,
        *,
        stream_factory: Callable[[], Any] | None = None,
        track_factory: Callable[[], Any] | None = None,
        pose: Any = None,
        face: Any = None,
        on_incident: Callable[[Incident], Any] | None = None,
        recorder: Any = None,
        face_gate_policy: Any = None,
        extra_closers: list[Any] | None = None,
    ) -> None:
        self.camera = camera
        # 1.5：按摄像头覆盖构建的组件（pose/face/face_gate），worker 停止时统一 close()
        self._extra_closers: list[Any] = list(extra_closers or [])
        self.settings = settings
        self.db = db
        self.detector = detector
        self.vlm = vlm
        self.pose = pose
        self.face = face
        # D：人脸门控判定策略；None 时 _face_gate 退回默认 ThreeBandPolicy
        self.face_gate_policy = face_gate_policy
        self.on_incident = on_incident
        # 事件触发录像管理器（None=不录制，供手工构造 worker 的调用方省略）
        self.recorder = recorder
        self._init_buffers(rules, settings)
        self._init_transport(camera, settings, stream_factory)
        self._init_identity(settings)
        # 跟踪检测器每路独立：ByteTrack 的 persist 状态保存在模型实例内，
        # 全局共享会导致不同摄像头间 track_id 串号。
        self._track_detector: Any = None
        if self.track_enabled:
            self._init_tracker_impl(camera, settings)
        if self.track_enabled and self._track_detector is None:
            self._init_tracker_fallback(camera, detector, track_factory)
        self._init_status(camera, rules)

    def _init_buffers(self, rules: list[EventRule], settings: Settings) -> None:
        """初始化规则运行时、帧缓冲与预取配置。"""
        self.runtimes: dict[str, RuleRuntime] = {r.id: RuleRuntime(r) for r in rules}
        # 按摄像头+规则加载空间级区域（启用绑定+启用区域），并恢复 schedule 规则状态。
        self.rule_zones: dict[str, Any] = load_camera_zones(self.db, self.camera.id, [r.id for r in rules])
        for rid, rt in self.runtimes.items():
            zone = self.rule_zones.get(rid)
            rt.zone_id_applied = zone.id if zone is not None else ""
        restore_rule_verdicts(self.db, settings, self.camera.id, self.runtimes)
        # 恢复绑定区域最近传感器状态到规则运行时（不触发强制复核，避免启动即刷 VLM）。
        restore_rule_sensors(self.db, self.camera.id, self.runtimes)
        # 仅当存在 motion 模式规则且全局开关开启时才算帧差，零多余开销。
        motion_rules = [r for r in rules if r.trigger_mode == TriggerMode.MOTION]
        self.motion_rules = motion_rules
        self.ring = FrameRing(settings.ring_max_frames)
        # 预触发小图缓冲。后台线程按固定 fps 抓缩略帧，
        # 触发时用它的触发前片段 + 主 ring 的触发后片段拼窗口，解决"缓冲只有一帧"。
        self.prefetch_enabled = bool(settings.prefetch_enabled) and any(
            r.trigger_mode == TriggerMode.OBJECT and r.pre_buffer_s > 0 for r in rules
        )
        self.prefetch_fps = max(1.0, float(settings.prefetch_fps))
        self.prefetch_width = max(80, int(settings.prefetch_width))
        self.thumb_ring = FrameRing(settings.ring_max_frames)

    def _init_transport(
        self,
        camera: Camera,
        settings: Settings,
        stream_factory: Callable[[], Any] | None,
    ) -> None:
        """初始化单路流、线程池与共享帧源（预取/运动检测挂在其上）。"""
        # 单 RTSP 连接：唯一取帧线程拥有 VideoCapture，主循环与预取共享它发布的帧。
        self._stream = (stream_factory() if stream_factory else self._default_stream())
        self._tune_stream(self._stream)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"vlm-{camera.id}")
        # 证据保存（摔倒会逐帧重跑姿态）改到单线程后台执行，不阻塞主循环
        self._evidence_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"evidence-{camera.id}"
        )
        self._last_keepalive_ts = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        from ..streaming.shared import SharedFrameSource
        motion_rules = self.motion_rules
        self._frame_source = SharedFrameSource(
            self._stream,
            thumb_ring=self.thumb_ring if self.prefetch_enabled else None,
            thumbnail=self._thumbnail,
            prefetch_enabled=self.prefetch_enabled,
            prefetch_fps=self.prefetch_fps,
            rebuild_allowed=self._stream_is_safe_to_rebuild,
            buffer_s=float(settings.stream_buffer_s or 0.0),
            motion_enabled=bool(settings.motion_enabled) and bool(motion_rules),
            motion_fps=float(settings.motion_fps),
            motion_diff_width=int(settings.motion_diff_width),
            motion_threshold=max((r.motion_threshold for r in motion_rules), default=0.02),
            motion_hold_s=max((r.motion_hold_s for r in motion_rules), default=8.0),
        )

    def _init_identity(self, settings: Settings) -> None:
        """初始化每摄像头独立的身份跟踪器与跟踪开关。"""
        # 每摄像头一个身份跟踪器（跨本摄像头规则共享，按 track_id 隔离，绝不跨摄像头）。
        # track_enabled=0 时仍构造但不被门控调用，零开销；门控按逐帧结果判定。
        self.identity = IdentityTracker(
            min_px=settings.track_anchor_min_px,
            min_det=settings.track_anchor_min_det,
            top_k=int(settings.track_anchor_top_k),
            max_age_s=float(settings.track_max_age_s),
            grace_s=float(settings.track_grace_s),
        )
        self.track_enabled = resolve_track_enabled(self.camera, settings)

    def _init_tracker_impl(self, camera: Camera, settings: Settings) -> None:
        """优先按 CAMWATCH_TRACKER_IMPL 构建显式跟踪器组件。"""
        # 注入的 detector 若自带 track()（如 StubDetector）则复用；否则仅使用显式注入的
        # track_factory 构造独立实例。绝不在此硬编码回退到 YoloDetector：否则第三方
        # detector 在开启跟踪时会被静默旁路，破坏组件可替换性。
        # 1.2：显式 CAMWATCH_TRACKER_IMPL 优先（工厂 (settings, camera) -> 跟踪器）
        from ..overrides import camera_override

        override = camera_override(camera, "tracker")
        tracker_impl = override or (getattr(settings, "tracker_impl", "") or "").strip().lower()
        if tracker_impl:
            from .. import registry

            try:
                candidate, _ = registry.build_component(
                    "tracker", tracker_impl, settings, camera, default="yolo",
                    wrap_guard=True,
                )
                if hasattr(candidate, "track"):
                    self._track_detector = candidate
                else:
                    logger.warning(
                        "摄像头 %s 的 tracker 实现 %r 返回对象不支持 track()，已忽略",
                        camera.name, tracker_impl,
                    )
            except Exception as exc:  # noqa: BLE001 - 退回下面既有跟踪选择逻辑
                logger.warning(
                    "摄像头 %s 的 tracker 实现 %r 不可用，退回默认跟踪逻辑: %s",
                    camera.name, tracker_impl, exc,
                )

    def _init_tracker_fallback(
        self, camera: Camera, detector: Detector | None, track_factory: Callable[[], Any] | None
    ) -> None:
        """未解析到显式 tracker 时，按 detector.track() / track_factory 选择，均不可用则关闭跟踪。"""
        if detector is not None and hasattr(detector, "track"):
            self._track_detector = detector
        elif track_factory is not None:
            try:
                candidate = track_factory()
                if hasattr(candidate, "track"):
                    self._track_detector = candidate
                else:
                    self.track_enabled = False
                    logger.warning(
                        "摄像头 %s 的 track_factory 返回对象不支持 track()，已关闭跟踪",
                        camera.name,
                    )
            except Exception as exc:  # noqa: BLE001 - 建跟踪实例失败则退回普通 detect()
                logger.warning("摄像头 %s 跟踪检测器创建失败，退回 detect(): %s",
                               camera.name, exc)
                self._track_detector = None
        else:
            self.track_enabled = False
            logger.warning(
                "摄像头 %s 启用了跟踪，但 detector(%s) 不支持 track() 且未注入 track_factory，"
                "已关闭跟踪（不会静默回退到 YoloDetector）",
                camera.name, type(detector).__name__ if detector is not None else "None",
            )

    def _init_status(self, camera: Camera, rules: list[EventRule]) -> None:
        """初始化状态锁与初始 CameraStatus（含 per-rule 占位条目）。"""
        self._status_lock = threading.Lock()
        # 冷却字段同时被主循环与 API（手动重置）访问，用可重入锁保证组合操作原子性。
        self._cooldown_lock = threading.RLock()
        # VLM 降级探测的全局节流：一个摄像头下多个规则共享一个探测节拍，
        # 避免 VLM 持续不可用时 N 个规则各探一次把失败调用放大 N 倍。
        # 用 -inf 而非 0.0 作「从未探测」哨兵：monotonic 起点随系统 uptime 变化，
        # 在刚启动的 CI runner 上 now < 探测间隔时 0.0 会误判为已占用节拍。
        self._last_probe_ts = float("-inf")
        self._probe_lock = threading.Lock()
        # 最近一次写入 cameras.status 的状态；相同状态重复上报时跳过写库。
        self._persisted_state: PipelineState | None = None
        self._status = CameraStatus(
            camera_id=camera.id,
            camera_name=camera.name,
            state=PipelineState.CONNECTING,
            # per-rule 状态数组从启动就有全量条目，不必等第一次状态切换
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
        # 停止该摄像头进行中的事件录像（已绑定事件的片段仍会正常收尾）
        if self.recorder is not None:
            try:
                self.recorder.cancel_camera(self.camera.id)
            except Exception:  # noqa: BLE001
                pass
        for comp in getattr(self, "_extra_closers", []):
            close = getattr(comp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:  # noqa: BLE001 - 清理覆盖组件失败不影响停止
                    logger.warning("摄像头 %s 覆盖组件关闭失败: %s", self.camera.id, exc)
        self._extra_closers = []
        self._update_status(state=PipelineState.STOPPED, message="已停止")


    def _thumbnail(self, frame: Any) -> Any:
        """缩略化：优先 cv2，缺依赖时退回 numpy 切片（无需 opencv 也能自测）。"""
        try:
            h, w = frame.shape[:2]
            if w <= self.prefetch_width:
                return frame
            scale = self.prefetch_width / float(w)
            import cv2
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

        预取关闭或还没攒到帧时，触发前帧直接从主 ring 取。
        """
        pre: list[FrameItem] = []
        if self.prefetch_enabled and pre_buffer_s > 0:
            pre = self.thumb_ring.window(trigger_ts - pre_buffer_s, trigger_ts)
        # 触发后片段从触发时刻起（含触发那一帧），与 pre 按时间无缝衔接、不重复
        post = self.ring.window(trigger_ts, end_ts)
        if pre:
            return pre + post
        # 没有预取帧时整段都从主 ring 取（含触发前）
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
            persist_state: PipelineState | None = None
            if state is not None:
                s.state = state
                if state != self._persisted_state:
                    self._persisted_state = state
                    persist_state = state
            if rule is not None:
                s.active_rule = rule
                # IDLE 巡检与规则状态切换都会同步 per-rule 条目，
                # 避免状态数组停在 "connecting / 等待启动"。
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
                # last_sample_ts 只在取帧时刷新，语义固定为"最近一次取帧"，
                # 不受 VLM 完成事件影响，采样心跳因此可信。
            if incident:
                s.incidents += 1
            if vlm_failure is True:
                s.vlm_errors += 1
                s.degraded = True
            elif vlm_failure is False:
                s.degraded = False
            s.updated_at = time.time()
        if persist_state is not None:
            self.db.set_camera_status(self.camera.id, persist_state.value)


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
            # 前端按此墙上截止时间自行倒计时，文案不随后端状态刷新变化。
            entry["cooldown_until_wall"] = rt.cooldown_until_wall
        entry["updated_at"] = time.time()


    def _set_rule_state(self, rt: RuleRuntime, state: PipelineState, message: str) -> None:
        rt.state = state
        text = f"[{rt.rule.name}] {message}"
        # per-rule 状态数组由 _update_status 统一同步（见 _sync_rule_entry_locked）
        self._update_status(state=state, rule=rt.rule.id, message=text, error="")
