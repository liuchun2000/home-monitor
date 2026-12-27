"""应用装配：把配置、存储、组件与管道总管组装成 AppState。

装配顺序（``build_state``）：
  1. 存储后端：``db`` 由调用方注入或经 ``storage.build_storage(settings)`` 构造，
     均经过 ``validate_storage`` 的成员与签名校验；注入实例的所有权移交 AppState。
  2. 组件解析：按 ``CAMWATCH_<KIND>_IMPL`` 经 ``camwatch.registry`` 解析视觉算法、
     流源/跟踪器/编码器与通知策略，逐个做契约协商、形状/签名校验与守卫包装；
     任一失败只记入 ``component_errors`` 并按默认实现或降级路径继续装配。
  3. 横切装配：用 ``GlobalVlmExecutor`` 包装 VLM（全局优先级队列与并发限流），
     组装 ``PolicyNotifier`` / ``EventBus``（含第三方事件订阅者）、
     ``RecordingManager``、``HealthMonitor`` 与宠物/传感器/HA 可选服务。
  4. 构造 ``Supervisor`` 与 ``AppState``；摄像头 worker 由后续启动流程按库配置拉起。

可注入组件与降级边界：
  - ``pose``（摔倒初筛，CAMWATCH_POSE_ENABLED=0 关闭）与 ``face``（陌生人初筛，
    CAMWATCH_FACE_ENABLED=0 关闭）为 None 时，规则的 use_pose / use_face 只走 YOLO 命中；
  - ``face_gate`` 为人脸门控判定策略，与 face 识别器独立；摄像头可通过
    ``component_overrides`` 按路覆盖结构组件及部分算法组件；
  - 宠物、传感器、HA 依赖可选仓储能力（PetRepository / SensorRepository）或外部 broker，
    缺失时自动降级为不可用，不影响主识别链路。

演示模式（CAMWATCH_STUB=1）使用合成视频源与 stub 视觉组件，*_impl 仅对
notifier / face_gate / notify_policy 生效；事件订阅者与插件路由同样加载。

第三方扩展点：``camwatch.components`` / ``camwatch.events`` / ``camwatch.routes`` /
``camwatch.pet_reid`` / ``camwatch.camera_control`` 五组 entry_points；装配结果与校验报告写入 AppState 供
``/api/health`` 与 ``--check`` 暴露。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable

from ..config import Settings
from ..events import INCIDENT_EVENT, EventBus, discover_event_subscribers
from ..health import HealthMonitor
from ..models import NotificationPolicy
from ..notify import (
    CompositeNotifier,
    Notifier,
    PolicyNotifier,
    parse_notifier_impls,
)
from ..pipeline.supervisor import Supervisor
from ..recording import RecordingManager
from ..storage import Storage, build_storage, validate_storage
from ..streaming.synthetic import SyntheticStream
from ..vision.detector import Detector, StubDetector
from ..vision.face import StubFaceRecognizer
from ..vision.pose import StubPoseEstimator
from ..vision.vlm import StubVlm, VlmAnalyzer
from ..vision.vlm_executor import GlobalVlmExecutor
from .state import AppState

logger = logging.getLogger(__name__)


class _Assembler:
    """按配置解析与构造组件，记录装配结果与降级错误（build_state 的内部实现）。"""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        from ..registry import CONTRACT_VERSION, DEFAULT_IMPL

        self.contract_version = CONTRACT_VERSION
        self.default_impl = DEFAULT_IMPL
        self.component_errors: dict[str, str] = {}
        self.effective_impls: dict[str, str | None] = {k: None for k in DEFAULT_IMPL}
        self.component_contracts: dict[str, str | None] = {k: None for k in DEFAULT_IMPL}
        # 1.5：契约深度校验报告 / 实现来源审计 / 守卫代理（供 /api/health 与 --check）
        self.component_validations: dict[str, dict[str, Any]] = {}
        self.component_sources: dict[str, dict[str, Any]] = {}
        self.component_guards: dict[str, Any] = {}
        # 1.4：第三方事件订阅结果（camwatch.events entry_points，按事件名/订阅者名记录）
        self.event_subscribers: list[dict[str, Any]] = []
        self.event_errors: dict[str, str] = {}

    def _disable(self, kind: str) -> None:
        self.effective_impls[kind] = None
        self.component_contracts[kind] = None

    def _guard(
        self, kind: str, comp: Any, resolved_name: str, declared: str | None,
        *, key: str | None = None,
    ) -> Any:
        """契约深度校验 + 来源审计 + 守卫代理（1.5）。

        校验不通过（含 async 契约方法）抛 ``PluginContractError`` 交给调用方走降级；
        通过则包装为 ``ComponentGuard``（异常归一化/返回值校验/熔断/close 超时）。
        """
        from ..guards import guard_component
        from ..registry import PluginContractError, component_source, validate_component

        report = validate_component(
            kind, comp, name=resolved_name, contract=declared, deep=True
        )
        slot = key or kind
        self.component_validations[slot] = report.as_dict()
        if not report.ok:
            errors = [i for i in report.issues if i.severity == "error"]
            detail = "；".join(
                f"{i.method or '契约'}: {i.message}" for i in errors
            )
            if any(i.code in ("signature", "async_method") for i in errors):
                detail = f"契约方法签名不兼容: {detail}"
            close = getattr(comp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - 拒绝阶段关闭失败不覆盖原错误
                    pass
            raise PluginContractError(
                f"{kind} 实现 {resolved_name!r} 契约结构不兼容: {detail}", declared=declared
            )
        self.component_sources[slot] = component_source(kind, resolved_name)
        guard = guard_component(
            kind, comp, name=resolved_name, contract=declared,
            failure_threshold=self.s.component_guard_threshold,
            cooldown_s=self.s.component_guard_cooldown_s,
            close_timeout_s=self.s.component_guard_close_timeout_s,
        )
        self.component_guards[slot] = guard
        return guard

    def resolve(self, kind: str, name: str, *, fallback_to_default: bool) -> Any:
        """按注册点装配组件；契约解析与校验统一委托 registry，失败走降级路径。

        契约不兼容的插件在构造前即被拒绝（工厂体不会执行）；若工厂未声明而组件
        类/实例声明了不兼容契约，则先调用可选 close() 再拒绝。未声明在 1.x 期间
        按兼容处理并告警一次，contracts 记为 "undeclared"。装配成功后经
        ``_guard`` 做结构化校验、记录来源并包装 ComponentGuard。
        """
        from ..registry import build_component_info

        s = self.s
        default = self.default_impl[kind]
        try:
            comp, declared, resolved_name = build_component_info(
                kind, name, s, default=default
            )
            guarded = self._guard(kind, comp, resolved_name, declared)
            self.component_contracts[kind] = declared or "undeclared"
            self.effective_impls[kind] = resolved_name
            return guarded
        except Exception as exc:  # noqa: BLE001
            self.component_errors[kind] = str(exc)
            if not fallback_to_default:
                logger.warning("%s 实现 %r 不可用，已关闭该组件: %s", kind, name, exc)
                self._disable(kind)
                return None
            logger.warning("%s 实现 %r 不可用，退回默认 %s: %s", kind, name, default, exc)
            try:
                comp, declared, resolved_name = build_component_info(
                    kind, "", s, default=default
                )
                guarded = self._guard(kind, comp, resolved_name, declared)
            except Exception as exc2:  # noqa: BLE001 - 默认实现也失败时不能让启动崩溃
                self.component_errors[kind] = f"{exc}；默认实现 {default} 亦不可用: {exc2}"
                logger.warning(
                    "%s 默认实现 %s 亦不可用，已关闭该组件: %s", kind, default, exc2
                )
                self._disable(kind)
                return None
            self.effective_impls[kind] = resolved_name
            self.component_contracts[kind] = declared or self.contract_version
            return guarded

    def resolve_chain(
        self, kind: str, single_name: str, names: list[str], *, fallback_to_default: bool = True
    ) -> Any:
        """failover 多实现装配：`CAMWATCH_<KIND>_IMPLS` 非空时构建有序链。

        每个成员独立解析/深校验/守卫包装；单个成员失败记入 component_errors 并跳过，
        全部失败时走单实现解析（回退默认实现）。健康接口的 validation/sources/guards
        写入聚合信息（含 members 明细）。
        """
        if not names:
            return self.resolve(kind, single_name, fallback_to_default=fallback_to_default)
        from ..failover import FailoverChain
        from ..guards import guard_component
        from ..registry import (
            PluginContractError,
            build_component_info,
            component_source,
            validate_component,
        )

        s = self.s
        members: list[Any] = []
        resolved: list[str] = []
        guards: list[Any] = []
        reports: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        contracts: list[str | None] = []
        # 逐个成员独立解析 → 深校验 → 守卫包装；成员失败只记 component_errors 并跳过，
        # 校验不通过时先尝试 close() 释放已构造实例，防止半初始化资源泄漏。
        for name in names:
            try:
                raw, declared, resolved_name = build_component_info(
                    kind, name, s, default=self.default_impl[kind]
                )
                report = validate_component(
                    kind, raw, name=resolved_name, contract=declared, deep=True
                )
                reports.append(report.as_dict())
                if not report.ok:
                    detail = "；".join(
                        f"{i.method or '契约'}: {i.message}"
                        for i in report.issues if i.severity == "error"
                    )
                    close = getattr(raw, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:  # noqa: BLE001 - 拒绝阶段关闭失败不覆盖原错误
                            pass
                    raise PluginContractError(
                        f"{kind} 实现 {resolved_name!r} 契约结构不兼容: {detail}",
                        declared=declared,
                    )
                guard = guard_component(
                    kind, raw, name=resolved_name, contract=declared,
                    failure_threshold=s.component_guard_threshold,
                    cooldown_s=s.component_guard_cooldown_s,
                    close_timeout_s=s.component_guard_close_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 - 单个成员失败不阻断其它成员
                self.component_errors[f"{kind}:{name}"] = str(exc)
                logger.warning("%s 实现 %r 不可用，已跳过: %s", kind, name, exc)
                continue
            members.append(guard)
            guards.append(guard)
            resolved.append(resolved_name)
            contracts.append(declared)
            sources.append(component_source(kind, resolved_name))
        # 全部成员不可用时回退单实现解析（可能是默认实现），保证主链路仍可装配。
        if not members:
            logger.warning("%s 多实现配置 %r 均不可用，回退默认/单实现", kind, names)
            return self.resolve(kind, "", fallback_to_default=fallback_to_default)
        # 单成员与多成员统一包装为 FailoverChain，使 /api/health 的熔断与
        # failover 统计结构一致，调用方无需按成员数量区分返回类型。
        chain = FailoverChain(kind, guards, resolved)
        self.effective_impls[kind] = ",".join(resolved)
        self.component_contracts[kind] = contracts[0] or "undeclared"
        self.component_validations[kind] = {
            "kind": kind.lower(), "name": ",".join(resolved),
            "contract": contracts[0], "ok": True, "status": "ok", "deep": True,
            "issues": [], "members": reports,
        }
        self.component_sources[kind] = {
            "kind": kind.lower(), "name": ",".join(resolved),
            "builtin": all(bool(src.get("builtin")) for src in sources),
            "module": "", "distribution": "", "version": "",
            "members": sources,
        }
        self.component_guards[kind] = chain
        return chain

    def resolve_lazy(self, kind: str, name: str) -> None:
        """解析并校验「延迟构造」类实现（stream/tracker/clip_encoder），不构造实例。

        这三类在 worker / recorder 内部按摄像头或片段构造（工厂带上下文参数），
        此处只做解析与契约校验并写入可观测字段；构造期再次经 registry 校验，
        插件不可用会在实际使用点退回到内置默认并告警。
        """
        from ..registry import component_source, resolve_checked

        default = self.default_impl[kind]
        try:
            info = resolve_checked(kind, name, default=default)
            self.component_contracts[kind] = info.contract or "undeclared"
            self.effective_impls[kind] = info.name
            self.component_validations[kind] = {
                "kind": kind, "name": info.name, "contract": info.contract,
                "ok": True, "status": "lazy", "deep": False, "issues": [],
            }
            self.component_sources[kind] = component_source(kind, info.name)
        except Exception as exc:  # noqa: BLE001
            self.component_errors[kind] = str(exc)
            logger.warning("%s 实现 %r 不可用，使用默认 %s: %s", kind, name, default, exc)
            self.effective_impls[kind] = default
            self.component_contracts[kind] = self.contract_version

    def resolve_notifier_chain(self, names: list[str]) -> tuple[Notifier, list[str]]:
        """按配置顺序构造多通知通道（fan-out）；失败成员记错误并跳过。

        每个成员经 ``build_component_info`` 走完整契约协商 + 形状/签名校验；
        成员失败记入 ``component_errors["notifier:<name>"]``；全部失败时退回默认通知器。
        """
        from ..registry import build_component_info

        s = self.s
        members: list[Notifier] = []
        resolved: list[str] = []
        for name in names:
            try:
                comp, declared, resolved_name = build_component_info(
                    "notifier", name, s, default=self.default_impl["notifier"]
                )
                comp = self._guard(
                    "notifier", comp, resolved_name, declared,
                    key=f"notifier:{name}",
                )
            except Exception as exc:  # noqa: BLE001 - 单个通道失败不阻断其它通道
                self.component_errors[f"notifier:{name}"] = str(exc)
                logger.warning("通知通道 %r 不可用，已跳过: %s", name, exc)
                continue
            members.append(comp)
            resolved.append(resolved_name)
            if not self.component_contracts.get("notifier"):
                self.component_contracts["notifier"] = declared or "undeclared"
        if not members:
            logger.warning("notifier_impls=%r 均不可用，退回默认通知器", names)
            fallback = self.resolve("notifier", "", fallback_to_default=True)
            fallback_name = self.effective_impls.get("notifier") or self.default_impl["notifier"]
            return fallback, [str(fallback_name)]
        self.effective_impls["notifier"] = resolved[0] if len(resolved) == 1 else ",".join(resolved)
        if len(members) == 1:
            return members[0], resolved
        return CompositeNotifier(members), resolved

    def assemble_vision(
        self, stub: bool
    ) -> tuple[Detector | None, VlmAnalyzer, Any, Any, Callable[[], Any] | None]:
        """装配视觉组件（detector/vlm/pose/face）与演示模式合成流工厂。"""
        s = self.s
        stream_factory: Callable[[], Any] | None = None
        detector: Detector | None
        vlm: VlmAnalyzer
        pose: Any = None
        face: Any = None
        if stub:
            # 第一帧空、之后一直"有人"：演示时能稳定走到姿态确认 → 加密采样 → VLM
            detector = StubDetector([[], ["person"]])
            vlm = StubVlm(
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
            # 演示模式固定合成流，不读 CAMWATCH_STREAM_IMPL；健康接口必须如实反映这一点
            stream_factory = lambda: SyntheticStream()
            self.effective_impls["stream"] = "synthetic"
            self.component_contracts["stream"] = self.contract_version
            # 1.5：演示模式的四个 Stub 视觉组件同样经校验与守卫包装，健康接口口径一致
            detector = self._guard("detector", detector, "stub", self.contract_version)
            vlm = self._guard("vlm", vlm, "stub", self.contract_version)
            pose = self._guard("pose", pose, "stub", self.contract_version)
            face = self._guard("face", face, "stub", self.contract_version)
            for kind in ("detector", "vlm", "pose", "face"):
                self.effective_impls[kind] = "stub"
                self.component_contracts[kind] = self.contract_version
                self.component_sources[kind] = {
                    "kind": kind, "name": "stub", "builtin": True,
                    "module": __name__, "distribution": "camwatch",
                    "version": self.contract_version,
                }
        else:
            # 视觉/通知五类组件经注册点装配（内置默认实现 + 第三方 entry_points）；
            # face_gate 策略在 if/else 外统一装配，演示模式也可替换。
            # 关键组件（detector/vlm/notifier）失败退回默认；可选初筛（pose/face）失败
            # 置 None 时规则仅用 YOLO 命中；所有失败原因写进 component_errors。
            from ..registry import parse_component_impls

            detector = self.resolve_chain(
                "detector", s.detector_impl, parse_component_impls(s, "detector"),
                fallback_to_default=True,
            )
            vlm = self.resolve_chain(
                "vlm", s.vlm_impl, parse_component_impls(s, "vlm"),
                fallback_to_default=True,
            )
            if s.pose_enabled:
                pose = self.resolve("pose", s.pose_impl, fallback_to_default=False)
            if s.face_enabled:
                face = self.resolve("face", s.face_impl, fallback_to_default=False)
        return detector, vlm, pose, face, stream_factory

    def build_track_factory(self) -> Callable[[], Any] | None:
        """仅使用内置 detector 默认实现时提供跟踪检测器工厂。

        ByteTrack 的 persist 状态在模型实例内，每路必须独立实例。经 registry 构造，
        按协议方法判断能力而不耦合具体内置类；第三方 detector 若要支持跟踪，须自行实现
        track()（见 camwatch.plugins.TrackableDetector），不会被静默替换成内置实现。
        """
        s = self.s

        def _make_track_detector() -> Any:
            from ..registry import build_component

            comp, _ = build_component(
                "detector", "", s, default=self.default_impl["detector"], wrap_guard=True
            )
            return comp

        return (
            _make_track_detector
            if self.effective_impls.get("detector") == self.default_impl["detector"] else None
        )

    def resolve_lazy_components(self, stub: bool) -> Any:
        """解析结构组件（stream/tracker/clip_encoder）与通知策略扩展点，返回通知策略引擎。"""
        s = self.s
        # 1.2 结构组件：只做解析与契约校验，实例由 worker/recorder 按上下文延迟构造。
        # 演示模式下 stream 固定 SyntheticStream，不解析 stream_impl，避免健康接口失真。
        if not stub:
            self.resolve_lazy("stream", s.stream_impl)
        self.resolve_lazy("tracker", s.tracker_impl)
        self.resolve_lazy("clip_encoder", s.clip_encoder_impl)

        # 1.3 通知策略扩展点：决定事件是否发布（静默/去重/摘要），与 notifier 发布通道正交
        return self.resolve("notify_policy", s.notify_policy_impl, fallback_to_default=True)

    def assemble_notify(
        self, db: Storage, notify_policy_engine: Any
    ) -> tuple[Notifier, PolicyNotifier, list[str], EventBus]:
        """装配通知通道、通知策略外挂层与事件总线（策略订阅优先级最高）。"""
        s = self.s
        # MQTT 通知。on_incident 在事件落库后被调用，把事件发布到 emqx 等总线。
        # 演示模式默认不发到真实 broker，除非显式开启 CAMWATCH_MQTT_ENABLED=1。
        # notifier 支持多通道广播（CAMWATCH_NOTIFIER_IMPLS，fan-out）；其余 kind 仅单实现。
        # 通知策略层始终在最外层：先裁决一次，再把放行的事件发给各通道。
        notifier_names = parse_notifier_impls(s)
        notifier_members: list[str]
        if notifier_names:
            base_notifier, notifier_members = self.resolve_notifier_chain(notifier_names)
        else:
            base_notifier = self.resolve("notifier", s.notifier_impl, fallback_to_default=True)
            current = self.effective_impls.get("notifier")
            notifier_members = [str(current)] if current else []

        # 通知策略外挂层（静默/去重/critical 穿透）。策略为空时透传，不写决策。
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

        # 事件总线。通知策略订阅者优先级最高（裁决只做一次且先于其它副作用），
        # on_incident 适配为总线派发，Supervisor/Sampler/worker 无需感知总线存在。
        bus_error = ""
        try:
            event_bus = EventBus(
                async_mode=s.event_bus_mode or "sync",
                max_queue=s.event_bus_max_queue,
                handler_warn_s=s.event_handler_warn_s,
            )
        except ValueError as exc:
            bus_error = str(exc)
            logger.warning("事件总线配置非法，退回同步模式: %s", exc)
            event_bus = EventBus()
        event_bus.subscribe(INCIDENT_EVENT, policy_notifier.publish, priority=100)
        # 1.4：第三方事件订阅（camwatch.events entry_points）；默认 priority=0 在通知策略
        # 之后收到已裁决放行的事件，加载/契约失败只记 event_errors 并跳过。
        loaded, errors = discover_event_subscribers(event_bus)
        self.event_subscribers = [sub.as_dict() for sub in loaded]
        self.event_errors = errors
        if bus_error:
            self.event_errors["event_bus"] = bus_error
        return notifier, policy_notifier, notifier_members, event_bus

    def component_members(self, notifier_members: list[str]) -> dict[str, list[str]]:
        members: dict[str, list[str]] = {
            kind: ([name] if (name := self.effective_impls.get(kind)) else [])
            for kind in self.default_impl
        }
        if notifier_members:
            members["notifier"] = list(notifier_members)
        return members


def build_state(settings: Settings | None = None, *, db: Storage | None = None) -> AppState:
    """按配置装配完整应用状态（存储、组件、管道、通知、录像、健康监控）。

    ``db`` 为 None 时经 ``storage.build_storage(settings)`` 按配置构造后端（默认 SQLite）；
    传入时直接使用该 ``Storage`` 实现并先做协议校验（成员 + 宽松签名）。注入的存储
    实例所有权移交 ``AppState``，由 ``shutdown()`` 统一 ``close()``。
    """
    s = settings or Settings.load()
    if db is None:
        db = build_storage(s)
    else:
        validate_storage(db)
    stub = os.getenv("CAMWATCH_STUB", "0") == "1"
    assembler = _Assembler(s)

    detector, vlm, pose, face, stream_factory = assembler.assemble_vision(stub)
    track_factory = assembler.build_track_factory()
    # 门控策略与视觉组件解耦：演示模式也允许替换判定策略（默认 ThreeBandPolicy）
    face_gate_policy = assembler.resolve(
        "face_gate", s.face_gate_impl, fallback_to_default=True
    )
    notify_policy_engine = assembler.resolve_lazy_components(stub)

    # 用全局调度器包装 VLM（enabled=False 时透传）。所有 worker 共享这一个实例，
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

    notifier, policy_notifier, notifier_members, event_bus = assembler.assemble_notify(
        db, notify_policy_engine
    )
    on_incident = event_bus.emit_incident
    # 宠物丢失跨摄像头状态机（可选仓储能力 PetRepository；缺席时自动降级为不可用）。
    # 订阅 incident 事件并按配置启后台评估线程；AppState.shutdown() 统一 close。
    from ..pets import PetPresenceService

    pets = PetPresenceService(s, db, event_bus)
    pets.start()

    # 事件触发录像（门控通过即录片段）+ 保留策略；ffmpeg 缺失时自动降级为不录制。
    recorder = RecordingManager(s, db)
    recorder.start_background()
    # 健康告警（接口按需评估，不在此启动后台线程/推送）
    health_monitor = HealthMonitor(s)

    supervisor = Supervisor(
        s, db, detector, vlm_for_workers, stream_factory=stream_factory,
        track_factory=track_factory, pose=pose, face=face,
        on_incident=on_incident, recorder=recorder, face_gate_policy=face_gate_policy,
    )
    # 外部传感器输入与 VLM 融合（可选仓储能力 SensorRepository；按配置启 MQTT 订阅）。
    from ..sensors import SensorFusionService

    sensors = SensorFusionService(
        s, db, event_bus, worker_lookup=lambda: supervisor.workers
    )
    sensors.start()
    # Home Assistant 原生集成：MQTT Discovery 发布（默认关；复用 MQTT 连接配置）+ 事件订阅推送。
    from ..ha import HaDiscoveryService

    ha = HaDiscoveryService(s, db, event_bus, notifier=notifier)
    ha.start()
    # 摄像头控制驱动：并发加载所有品牌/型号插件，按摄像头分别解析（互不覆盖）。
    from ..camera_control import CameraControlRegistry

    camera_control = CameraControlRegistry()
    camera_control.discover(s)
    return AppState(
        s, db, detector, vlm_for_workers, supervisor, stub, pose, face,
        face_gate_policy=face_gate_policy, notifier=notifier,
        policy_notifier=policy_notifier,
        vlm_executor=vlm_executor,
        component_errors=assembler.component_errors,
        effective_impls=assembler.effective_impls,
        component_contracts=assembler.component_contracts,
        recorder=recorder,
        health_monitor=health_monitor,
        event_bus=event_bus,
        component_members=assembler.component_members(notifier_members),
        event_subscribers=assembler.event_subscribers,
        event_subscriber_errors=assembler.event_errors,
        component_validations=assembler.component_validations,
        component_sources=assembler.component_sources,
        component_guards=assembler.component_guards,
        pets=pets,
        sensors=sensors,
        ha=ha,
        camera_control=camera_control,
    )
