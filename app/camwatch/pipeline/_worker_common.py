"""sampler 及其 mixin 共享的类型化基类与顶层符号。

从 sampler.py 原样搬出：RuleRuntime、顶层函数、_EvidenceSnapshot。
sampler.py 会 re-export 这些符号，外部 import 路径不变。
WorkerBase 作为各 mixin 的共同基类，集中声明共享实例属性的类型，
避免 mixin 里用 getattr(self.settings, ...) 绕过类型检查。
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..config import Settings
from ..models import Camera, CameraStatus, EventRule, Incident, PipelineState
from ..storage import Storage
from ..vision.detector import Detector
from ..vision.identity import IdentityTracker
from ..vision.vlm import VlmAnalyzer, VlmVerdict
from .ring import FrameItem, FrameRing
from .worker_parts._gate_policy import FaceDecision

# 关键：mixin 与原 sampler 共享同一 logger 实例。原方法都在 sampler.py 里，
# 日志走 camwatch.pipeline.sampler；拆到 mixin 后若用 __name__ 会变成
# camwatch.pipeline.worker_parts.*，破坏按 logger 挂 handler 的调用方。
logger = logging.getLogger("camwatch.pipeline.sampler")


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


def resolve_track_enabled(camera: Camera, settings: Settings) -> bool:
    """跨帧身份跟踪开关的最终取值：单路覆盖优先，全局默认兜底。

    三态与默认不开：
      - camera.track_enabled is None → 沿用全局（Web UI 默认选项）；
      - camera.track_enabled is True / False → 本路强制开 / 关，忽略全局。
    默认不开由两层默认共同保证：Camera.track_enabled 默认 None，
    且 Settings.track_enabled 默认 False（CAMWATCH_TRACK_ENABLED=0）。
    例：全局=0、大门=None → 关；全局=0、大门=True → 开；全局=1、客厅=False → 关。
    这样 ``CAMWATCH_TRACK_ENABLED`` 仍是全局默认值，但可在单路「高级配置」里覆盖。
    """
    override = camera.track_enabled
    return bool(settings.track_enabled if override is None else override)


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
        # M5：当前生效区域 id（绑定/区域变更时重置 last_verdict，避免沿用旧区域状态）
        self.zone_id_applied: str = ""
        # M6：传感器融合上下文（按绑定区域匹配的最近传感器状态；None=无传感器）
        self.sensor_active: bool | None = None
        self.sensor_id: str = ""
        self.sensor_kind: str = ""
        self.sensor_state: str = ""
        self.sensor_zone_id: str = ""
        self.sensor_ts: str = ""
        self.sensor_force_check: bool = False   # 传感器触发：下一轮跳过无变化门控立即复核
        self.vlm_errors = 0           # 连续 VLM 失败次数（失败升级用）
        self.vlm_skip_logged = False  # 调试跳过提示只打印一次，避免持续采样刷屏
        self.yolo_hits = 0
        self.samples = 0
        # P1 初筛状态
        self.pose_since = 0.0         # 连续"疑似倒地"的起始时刻（monotonic）
        self.pose_hits = 0            # 连续倒地帧数
        # P3：人脸"确认陌生人"的跨帧投票时间戳（monotonic），避免单帧远景误判
        self.face_votes: list[float] = []
        self.face_decision: FaceDecision | str = ""  # 最近一次人脸判定
        self.gate_notes: dict[str, Any] = {}   # 本次触发时姿态/人脸的判断依据，写进事件证据
        # C2 候选先行：门控通过后先发一条 candidate 事件，VLM 返回后按复核结果更新它。
        self.candidate_incident_id: str = ""  # 已发候选事件的 id（空=本轮未发）
        self.candidate_is_cached: bool = False  # 当前候选只落本地、不告警（candidate_notify=False）
        # 块①：重试对同一帧窗口重提交，不重走门控/不重发候选。
        self.retry_frames: list[Any] = []      # 首次送 VLM 的帧，重试复用
        self.retry_pending: bool = False       # 冷却到期后是否要重试同一帧窗口
        # D1：本轮触发对应的事件录像句柄。OBJECT 规则门控通过即开始录；
        # schedule 规则不预录，VLM 命中/状态翻转真正要发事件时才补录。
        self.recording: Any = None
        self.recording_bound: bool = False   # 句柄是否已绑定到事件（粗判不绑定时保持 False）
        # 全局 VLM 队列繁忙属于跨摄像头资源竞争，不是本摄像头的事件冷却。
        # 单独记录等待截止，保留事件窗口重试，避免 A 的请求让 B 进入 COOLDOWN。
        self.resource_wait_until: float = 0.0
        # VLM 失败降级（仅 use_pose）：本规则是否处于"以姿态判定代替 VLM"状态。
        # per-rule 存在，全局 degraded 只是前端展示标志，不能拿它做降级判定。
        self.vlm_degraded: bool = False
        self.probe_pending: bool = False    # 冷却到期后是否要探测 VLM 是否恢复
        self.probe_inflight: bool = False   # 当前在途的 VLM 调用是不是一次降级探测
        self.fallback_incident_id: str = "" # 降级告警事件 id，探测成功后复核它而非重复告警
        self.probe_frames: list[FrameItem] = []  # 降级探测复用的最近窗口帧


class WorkerBase:
    """CameraWorker 各 mixin 共享状态的类型声明（仅类注解，不含运行逻辑）。

    拆分后的 mixin 通过继承本类获得 self.settings/self.camera/self.db 等的
    完整类型信息，无需再用 getattr(self.settings, "...", default) 猜测字段。
    """

    camera: Camera
    settings: Settings
    db: Storage
    detector: Detector | None
    vlm: VlmAnalyzer
    pose: Any
    face: Any
    on_incident: Callable[[Incident], Any] | None
    recorder: Any
    runtimes: dict[str, RuleRuntime]
    motion_rules: list[EventRule]
    rule_zones: dict[str, Any]
    ring: FrameRing
    thumb_ring: FrameRing
    prefetch_enabled: bool
    prefetch_fps: float
    prefetch_width: int
    identity: IdentityTracker
    track_enabled: bool
    _status: CameraStatus
    _status_lock: Any
    _cooldown_lock: Any
    _probe_lock: Any
    _last_probe_ts: float
    _last_keepalive_ts: float
    _stop: threading.Event
    _thread: threading.Thread | None
    _frame_source: Any
    _stream: Any
    _track_detector: Any
    _executor: Any
    _evidence_executor: Any

    if TYPE_CHECKING:
        # 跨 mixin / CameraWorker 调用的协作方法与属性：仅作类型声明，运行时不存在
        # （真正实现分布在对应 mixin 或 CameraWorker 中）。签名须与实现保持一致。
        def latest_frame(self) -> Any | None: ...
        def _build_window(self, trigger_ts: float, end_ts: float, pre_buffer_s: float) -> list[FrameItem]: ...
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
        ) -> None: ...
        def _set_rule_state(self, rt: RuleRuntime, state: PipelineState, message: str) -> None: ...
        def _set_cooldown(
            self, rt: RuleRuntime, seconds: float, *, now: float | None = None,
            persist: bool | None = None,
        ) -> None: ...
        def _clear_cooldown(self, rt: RuleRuntime) -> None: ...
        # 流健康与调度
        def _stream_health(self) -> dict[str, Any]: ...
        def _sync_stream_health(self) -> None: ...
        def _keepalive_frame(self, now: float) -> None: ...
        def _eval_interval(self, rt: RuleRuntime, now: float) -> float: ...
        def _next_due(self, now: float) -> float | None: ...
        # 门控（姿态 / 人脸）
        def _pose_assessments(self, frame: Any, hits: list[Any]) -> list[Any] | None: ...
        def _pose_gate(
            self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
        ) -> tuple[bool, str]: ...
        def _face_vlm_arbitration(self, rt: RuleRuntime) -> bool: ...
        def _face_gate(
            self, rt: RuleRuntime, ts: float, frame: Any, hits: list[Any]
        ) -> tuple[bool, str]: ...
        def _face_vote_step(
            self, rt: RuleRuntime, ts: float, passed: bool, *, vlm_arbitration: bool = True
        ) -> tuple[bool, str]: ...
        def _emit_face_authoritative(self, rt: RuleRuntime, now: float) -> None: ...
        # VLM 提交 / 轮询 / 降级探测
        def _submit_vlm(self, rt: RuleRuntime) -> None: ...
        def _launch_vlm(
            self, rt: RuleRuntime, frames: list[Any], *, update_status: bool = False
        ) -> None: ...
        def _poll_vlm(self, now: float) -> None: ...
        def _start_probe(self, rt: RuleRuntime, now: float) -> None: ...
        def _wait_for_vlm_resource(self, rt: RuleRuntime, verdict: VlmVerdict, now: float) -> None: ...
        # 证据与录像
        def _start_recording(self, rt: RuleRuntime, trigger_ts: float) -> None: ...
        def _ensure_recording(self, rt: RuleRuntime) -> None: ...
        def _cancel_unbound_recording(self, rt: RuleRuntime) -> None: ...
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
        ) -> Incident: ...

