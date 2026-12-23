"""应用装配：把配置、存储、视觉组件、管道管理器组装成全局状态。

CAMWATCH_STUB=1 时使用合成视频源 + stub 检测器/姿态/人脸/VLM，
无摄像头、无模型、无 insightface 也能演示整条链路。

P1 之后多了两个可注入组件：
  pose  姿态估计（摔倒初筛）——CAMWATCH_POSE_ENABLED=0 时关闭
  face  人脸比对（陌生人初筛）——CAMWATCH_FACE_ENABLED=0 时关闭
两者都传 None 时，规则里的 use_pose / use_face 会自动退回 P0 行为（只用 YOLO 命中）。

B3/D：真实模式下 detector/vlm/pose/face/notifier/face_gate 六类组件统一经
camwatch.registry 解析（默认实现 + 第三方 entry_points），分别由
CAMWATCH_<KIND>_IMPL 选择；face_gate 为人脸门控判定策略，与 face 识别器独立。
演示模式（CAMWATCH_STUB=1）固定使用 Stub 组件，*_impl 仅对通知器与门控策略生效。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import Settings
from ..health import HealthMonitor
from ..models import NotificationPolicy
from ..notify import Notifier, PolicyNotifier
from ..pipeline.supervisor import Supervisor
from ..recording import RecordingManager
from ..storage import Database, Storage
from ..streaming.synthetic import SyntheticStream
from ..vision.detector import Detector, StubDetector, YoloDetector
from ..vision.face import StubFaceRecognizer
from ..vision.pose import StubPoseEstimator
from ..vision.vlm import StubVlm, VlmAnalyzer
from ..vision.vlm_executor import GlobalVlmExecutor

logger = logging.getLogger(__name__)


def _close_component(name: str, comp: Any) -> None:
    """调用组件可选的 close()；异常只记日志，不阻断其余资源释放。

    `camwatch.plugins` 契约约定：第三方工厂返回的组件可实现 `close() -> None`
    释放模型、连接或后台线程，由 AppState.shutdown() 统一触发。
    """
    close = getattr(comp, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - 关闭阶段不能影响其它组件清理
        logger.warning("组件 %s 的 close() 失败: %s", name, exc, exc_info=True)


@dataclass
class AppState:
    settings: Settings
    db: Storage
    detector: Detector | None
    vlm: VlmAnalyzer
    supervisor: Supervisor
    stub: bool = False
    pose: Any = None
    face: Any = None
    face_gate_policy: Any = None  # 人脸门控判定策略（FaceGatePolicy）
    notifier: Notifier | None = None
    policy_notifier: PolicyNotifier | None = None  # A 组：供状态 API 读取静默/抑制计数
    # C3：全局 VLM 调度器（enabled=False 时为透传包装），供状态 API 与 shutdown 用
    vlm_executor: GlobalVlmExecutor | None = None
    # D3/D14：组件"声明启用"与"真正可用"分开记录，供 /api/health 与 --check 暴露
    component_errors: dict[str, str] = field(default_factory=dict)
    # 真实生效实现名（六类齐全；None=未装配/已关闭），由 build_state 装配时写入
    effective_impls: dict[str, str | None] = field(default_factory=dict)
    # 实际生效实现声明的契约版本（"1.1" / "undeclared" / None=未装配），供 /api/health 暴露
    component_contracts: dict[str, str | None] = field(default_factory=dict)
    # D 组：事件触发录像管理器（None=未启用录制）
    recorder: RecordingManager | None = None
    # E 组：系统健康告警评估器（接口 GET /api/health/alerts 使用）
    health_monitor: HealthMonitor | None = None

    def component_status(self) -> dict[str, Any]:
        """真实可用性 + 插件可观测性：impls 反映实际生效实现，失败原因写进 errors。"""
        from ..plugins import COMPONENT_KINDS, supports_face_library
        from ..registry import CONTRACT_VERSION, DEFAULT_IMPL, available

        declared: dict[str, str] = {
            kind: (
                getattr(self.settings, f"{kind}_impl", "") or DEFAULT_IMPL[kind]
            ).strip().lower()
            for kind in COMPONENT_KINDS
        }
        if self.stub:
            for kind in ("detector", "vlm", "pose", "face"):
                declared[kind] = "stub"
        impls: dict[str, str | None]
        if self.effective_impls:
            impls = {k: self.effective_impls.get(k, declared[k]) for k in COMPONENT_KINDS}
        else:
            # 兼容直接构造 AppState 的场景（未走 build_state）：按实例与 errors 推断
            impls = dict(declared)
            for kind, obj in (("pose", self.pose), ("face", self.face)):
                if obj is None:
                    impls[kind] = None
            for kind in self.component_errors:
                impls[kind] = (
                    None if kind in ("pose", "face") and getattr(self, kind) is None
                    else DEFAULT_IMPL[kind]
                )
        # 直接构造 AppState（未走 build_state）时按 impls 推断内置契约；
        # 走 build_state 时用装配期记录的真实声明值（含 "undeclared"）。
        contracts = {
            k: self.component_contracts.get(
                k, CONTRACT_VERSION if impls.get(k) is not None else None
            )
            for k in COMPONENT_KINDS
        }
        return {
            "pose_ready": self.pose is not None,
            "face_ready": self.face is not None,
            "detector_ready": self.detector is not None,
            "errors": dict(self.component_errors),
            "contract_version": CONTRACT_VERSION,
            "impls": impls,
            "contracts": contracts,
            "available": {kind: available(kind) for kind in COMPONENT_KINDS},
            # 组件可选能力：face_library=当前 face 组件是否实现 FaceLibrary（家人库管理）
            "capabilities": {"face_library": supports_face_library(self.face)},
        }

    def shutdown(self) -> None:
        self.supervisor.stop_all()
        if self.vlm_executor is not None:
            self.vlm_executor.close()
        if self.recorder is not None:
            self.recorder.close()
        if self.notifier is not None:
            self.notifier.close()
        # 插件生命周期：所有可替换组件统一触发可选 close()（notifier 已由
        # PolicyNotifier.close() 转调其内层，不重复调用）。
        for name, comp in (
            ("detector", self.detector),
            ("vlm", getattr(self.vlm_executor, "inner", None)
             if self.vlm_executor is not None else self.vlm),
            ("pose", self.pose),
            ("face", self.face),
            ("face_gate", self.face_gate_policy),
        ):
            _close_component(name, comp)
        self.db.close()


_state: AppState | None = None


def build_state(settings: Settings | None = None) -> AppState:
    s = settings or Settings.load()
    db = Database(s.db_path)
    stub = os.getenv("CAMWATCH_STUB", "0") == "1"

    stream_factory: Callable[[], Any] | None = None
    pose: Any = None
    face: Any = None
    component_errors: dict[str, str] = {}

    from ..registry import (
        CONTRACT_VERSION,
        DEFAULT_IMPL,
        PluginContractError,
        check_contract,
        contract_of,
    )
    from ..registry import resolve as resolve_component

    effective_impls: dict[str, str | None] = {k: None for k in DEFAULT_IMPL}
    component_contracts: dict[str, str | None] = {k: None for k in DEFAULT_IMPL}

    def _resolve(kind: str, name: str, *, fallback_to_default: bool) -> Any:
        """按注册点装配组件；先校验契约版本，失败记原因并走既有降级路径。

        契约不兼容的插件在构造前即被拒绝（工厂体不会执行）；若工厂未声明而组件
        类/实例声明了不兼容契约，则先调用可选 close() 再拒绝。未声明在 1.x 期间
        按兼容处理并告警一次，contracts 记为 "undeclared"。
        """
        default = DEFAULT_IMPL[kind]
        chosen = (name or "").strip().lower() or default
        try:
            factory = resolve_component(kind, name, default=default)
            factory_contract = contract_of(factory)
            ok, reason = check_contract(factory_contract)
            if not ok:
                raise PluginContractError(
                    f"{kind} 实现 {chosen!r} 契约不兼容: {reason}"
                )
            comp = factory(s)
            # 工厂未声明但组件类/实例声明时，以组件声明为准做二次校验
            instance_contract = contract_of(comp)
            declared: str | None
            if instance_contract is not None and instance_contract != factory_contract:
                ok2, reason2 = check_contract(instance_contract)
                if not ok2:
                    _close_component(f"{kind}:{chosen}", comp)
                    raise PluginContractError(
                        f"{kind} 实现 {chosen!r} 契约不兼容: {reason2}"
                    )
                declared = instance_contract
            else:
                declared = factory_contract
            if declared is None:
                logger.warning(
                    "%s 实现 %r 未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）",
                    kind, chosen,
                )
                component_contracts[kind] = "undeclared"
            else:
                component_contracts[kind] = declared
            effective_impls[kind] = chosen
            return comp
        except Exception as exc:  # noqa: BLE001
            component_errors[kind] = str(exc)
            if fallback_to_default:
                logger.warning("%s 实现 %r 不可用，退回默认 %s: %s", kind, name, default, exc)
                comp = resolve_component(kind, "", default=default)(s)
                effective_impls[kind] = default
                component_contracts[kind] = CONTRACT_VERSION
                return comp
            logger.warning("%s 实现 %r 不可用，已关闭该组件: %s", kind, name, exc)
            effective_impls[kind] = None
            component_contracts[kind] = None
            return None

    def _resolve_lazy(kind: str, name: str) -> None:
        """解析并校验「延迟构造」类实现（stream/tracker/clip_encoder），不构造实例。

        这三类在 worker / recorder 内部按摄像头或片段构造（工厂带上下文参数），
        此处只做解析与契约校验并写入可观测字段；构造期再次经 registry 校验，
        插件不可用会在实际使用点退回到内置默认并告警。
        """
        default = DEFAULT_IMPL[kind]
        chosen = (name or "").strip().lower() or default
        try:
            factory = resolve_component(kind, name, default=default)
            declared = contract_of(factory)
            ok, reason = check_contract(declared)
            if not ok:
                raise PluginContractError(f"{kind} 实现 {chosen!r} 契约不兼容: {reason}")
            if declared is None:
                logger.warning(
                    "%s 实现 %r 未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）",
                    kind, chosen,
                )
                component_contracts[kind] = "undeclared"
            else:
                component_contracts[kind] = declared
            effective_impls[kind] = chosen
        except Exception as exc:  # noqa: BLE001
            component_errors[kind] = str(exc)
            logger.warning("%s 实现 %r 不可用，使用默认 %s: %s", kind, name, default, exc)
            effective_impls[kind] = default
            component_contracts[kind] = CONTRACT_VERSION

    if stub:
        # 第一帧空、之后一直"有人"：演示时能稳定走到姿态确认 → 加密采样 → VLM
        detector: Detector | None = StubDetector([[], ["person"]])
        vlm: VlmAnalyzer = StubVlm(
            [{
                "is_event": True,
                "confidence": 0.92,
                "reason": "演示模式：VLM 判定命中",
                "description": "合成画面",
            }]
        )
        # 演示模式下姿态默认"确认倒地"、人脸默认"不认识"，摔倒与陌生人两条链路都能跑通
        pose = StubPoseEstimator([{"is_fall": True, "score": 0.85}])
        face = StubFaceRecognizer([{"known": False, "similarity": 0.18}])
        stream_factory = lambda: SyntheticStream()
        for kind in ("detector", "vlm", "pose", "face"):
            effective_impls[kind] = "stub"
            component_contracts[kind] = CONTRACT_VERSION
    else:
        # B3：视觉/通知五类组件经注册点装配（内置默认实现 + 第三方 entry_points）；
        # face_gate 策略在 if/else 外统一装配，演示模式也可替换。
        # 关键组件（detector/vlm/notifier）失败退回默认；可选初筛（pose/face）失败
        # 置 None 退回 P0 行为，与 D3 语义一致；所有失败原因写进 component_errors。
        detector = _resolve("detector", s.detector_impl, fallback_to_default=True)
        vlm = _resolve("vlm", s.vlm_impl, fallback_to_default=True)
        if s.pose_enabled:
            pose = _resolve("pose", s.pose_impl, fallback_to_default=False)
        if s.face_enabled:
            face = _resolve("face", s.face_impl, fallback_to_default=False)

    # 仅内置 YoloDetector 时提供跟踪检测器工厂：ByteTrack 的 persist 状态在模型实例内，
    # 每路必须独立实例。第三方 detector 若要支持跟踪，须自行实现 track()（见
    # camwatch.plugins.TrackableDetector），不会被静默替换成 YOLO。
    def _make_yolo_track_detector() -> Any:
        return YoloDetector(s.yolo_model, s.yolo_conf, s.yolo_iou, s.yolo_device)

    track_factory: Callable[[], Any] | None = (
        _make_yolo_track_detector if isinstance(detector, YoloDetector) else None
    )

    # 门控策略与视觉组件解耦：演示模式也允许替换判定策略（默认 ThreeBandPolicy）
    face_gate_policy = _resolve("face_gate", s.face_gate_impl, fallback_to_default=True)

    # 1.2 结构组件：只做解析与契约校验，实例由 worker/recorder 按上下文延迟构造
    _resolve_lazy("stream", s.stream_impl)
    _resolve_lazy("tracker", s.tracker_impl)
    _resolve_lazy("clip_encoder", s.clip_encoder_impl)

    # 1.3 通知策略扩展点：决定事件是否发布（静默/去重/摘要），与 notifier 发布通道正交
    notify_policy_engine = _resolve(
        "notify_policy", s.notify_policy_impl, fallback_to_default=True
    )

    # C3：用全局调度器包装 VLM（默认透传，行为不变）。所有 worker 共享这一个实例，
    # 由它统一做优先级排队 + 并发限流 + 有界队列，避免多路并发压垮 Ollama。
    vlm_executor = GlobalVlmExecutor(
        vlm,
        enabled=s.vlm_global_queue_enabled,
        max_concurrency=s.vlm_max_concurrency,
        queue_max=s.vlm_queue_max,
        wait_timeout_s=s.vlm_queue_wait_timeout_s,
        backlog_streak=s.vlm_backlog_streak,
    )
    vlm_for_workers: VlmAnalyzer = vlm_executor

    # P2：MQTT 通知。on_incident 在事件落库后被调用，把事件发布到 emqx 等总线。
    # 演示模式默认不发到真实 broker，除非显式开启 CAMWATCH_MQTT_ENABLED=1。
    base_notifier = _resolve("notifier", s.notifier_impl, fallback_to_default=True)

    # A 组：通知策略外挂层（静默/去重/critical 穿透）。策略为空时透传，行为同改造前。
    # 全局默认策略：静默窗口留空（不静默），去重窗口取 settings.notify_dedup_s（默认 0=不去重）。
    default_policy = NotificationPolicy(
        enabled=True,
        quiet_windows=[],
        dedup_window_s=s.notify_dedup_s,
        summary_notify=s.notify_summary,
    )

    def _get_policy(camera_id: str) -> NotificationPolicy | None:
        cam = db.get_camera(camera_id) if camera_id else None
        return cam.notify_policy if cam is not None else None

    policy_notifier = PolicyNotifier(
        base_notifier, _get_policy, db=db, default_policy=default_policy,
        engine=notify_policy_engine,
    )
    notifier: Notifier = policy_notifier
    on_incident = notifier.publish

    # D 组：事件触发录像（门控通过即录片段）+ 保留策略；ffmpeg 缺失时自动降级为不录制。
    recorder = RecordingManager(s, db)
    recorder.start_background()
    # E 组：健康告警（接口按需评估，不在此启动后台线程/推送）
    health_monitor = HealthMonitor(s)

    supervisor = Supervisor(
        s, db, detector, vlm_for_workers, stream_factory=stream_factory,
        track_factory=track_factory, pose=pose, face=face,
        on_incident=on_incident, recorder=recorder, face_gate_policy=face_gate_policy,
    )
    return AppState(
        s, db, detector, vlm_for_workers, supervisor, stub, pose, face,
        face_gate_policy=face_gate_policy, notifier=notifier,
        policy_notifier=policy_notifier,
        vlm_executor=vlm_executor,
        component_errors=component_errors,
        effective_impls=effective_impls,
        component_contracts=component_contracts,
        recorder=recorder,
        health_monitor=health_monitor,
    )


def get_state() -> AppState:
    global _state
    if _state is None:
        _state = build_state()
    return _state


def set_state(state: AppState | None) -> None:
    global _state
    _state = state
