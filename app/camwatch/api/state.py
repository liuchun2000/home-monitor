"""应用全局状态与 FastAPI 依赖：``AppState``、进程单例与 ``StateDep``。

装配逻辑在 ``camwatch/api/bootstrap.py``（``build_state``）；本模块只持有状态类型、
进程单例与请求级依赖，避免路由/鉴权仅需状态类型时拉起视觉与管道依赖。

路由应通过类型化依赖获取状态::

    from ..state import StateDep

    @router.get("/example")
    def example(st: StateDep) -> ...:
        return st.db.list_cameras()

``get_state()`` 保留给非请求上下文（启动/中间件/脚本）使用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends

from ..camera_control import CameraControlRegistry
from ..config import Settings
from ..events import EventBus
from ..health import HealthMonitor
from ..notify import Notifier, PolicyNotifier
from ..pipeline.supervisor import Supervisor
from ..recording import RecordingManager
from ..storage import Storage
from ..vision.detector import Detector
from ..vision.vlm import VlmAnalyzer
from ..vision.vlm_executor import GlobalVlmExecutor

if TYPE_CHECKING:
    from ..ha import HaDiscoveryService
    from ..pets import PetPresenceService
    from ..sensors import SensorFusionService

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
    # 全局 VLM 调度器（enabled=False 时为透传包装），供状态 API 与 shutdown 用
    vlm_executor: GlobalVlmExecutor | None = None
    # 组件"声明启用"与"真正可用"分开记录，供 /api/health 与 --check 暴露
    component_errors: dict[str, str] = field(default_factory=dict)
    # 真实生效实现名（各类齐全；None=未装配/已关闭），由 build_state 装配时写入
    effective_impls: dict[str, str | None] = field(default_factory=dict)
    # 实际生效实现声明的契约版本（"1.4" / "undeclared" / None=未装配），供 /api/health 暴露
    component_contracts: dict[str, str | None] = field(default_factory=dict)
    # 每类组件实际生效的实现名列表（notifier 可多通道，其余单实现）
    component_members: dict[str, list[str]] = field(default_factory=dict)
    # 事件触发录像管理器（None=未启用录制）
    recorder: RecordingManager | None = None
    # 系统健康告警评估器（接口 GET /api/health/alerts 使用）
    health_monitor: HealthMonitor | None = None
    # 进程内事件总线（事件落库后经 on_incident 派发，默认同步模式）
    event_bus: EventBus | None = None
    # 1.4：已订阅的第三方事件处理器元信息与加载/契约错误（camwatch.events entry_points）
    event_subscribers: list[dict[str, Any]] = field(default_factory=list)
    event_subscriber_errors: dict[str, str] = field(default_factory=dict)
    # 1.5：契约深度校验报告 / 实现来源审计 / 守卫代理统计（供 /api/health 暴露）
    component_validations: dict[str, dict[str, Any]] = field(default_factory=dict)
    component_sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    component_guards: dict[str, Any] = field(default_factory=dict)
    # 宠物丢失跨摄像头状态机（可选仓储能力 PetRepository；缺席时 available=False）
    pets: PetPresenceService | None = None
    # 外部传感器输入与 VLM 融合（可选仓储能力 SensorRepository；缺席时 available=False）
    sensors: SensorFusionService | None = None
    # Home Assistant 原生集成（MQTT Discovery 发布；未启用时 running=False）
    ha: HaDiscoveryService | None = None
    # 多品牌摄像头控制驱动（camwatch.camera_control entry_points，全部并发加载）
    camera_control: CameraControlRegistry | None = None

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
        guards: dict[str, Any] = {}
        for key, guard in self.component_guards.items():
            if isinstance(guard, dict):
                guards[key] = dict(guard)
                continue
            stats = getattr(guard, "stats", None)
            if callable(stats):
                try:
                    guards[key] = dict(stats())
                except Exception:  # noqa: BLE001 - 统计失败不影响健康接口
                    guards[key] = {}
        return {
            "pose_ready": self.pose is not None,
            "face_ready": self.face is not None,
            "detector_ready": self.detector is not None,
            "errors": dict(self.component_errors),
            "contract_version": CONTRACT_VERSION,
            "impls": impls,
            "contracts": contracts,
            "members": {kind: list(self.component_members.get(kind, [])) for kind in COMPONENT_KINDS},
            "available": {kind: available(kind) for kind in COMPONENT_KINDS},
            # 组件可选能力：face_library=当前 face 组件是否实现 FaceLibrary（家人库管理）
            "capabilities": {"face_library": supports_face_library(self.face)},
            # 1.5：结构化契约校验报告、实现来源审计、守卫运行态（熔断/违约/失败计数）
            "validation": {k: dict(v) for k, v in self.component_validations.items()},
            "sources": {k: dict(v) for k, v in self.component_sources.items()},
            "guards": guards,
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
        # 先停 HA Discovery 发布（退订事件并发离线可用性），再停传感器与宠物。
        if self.ha is not None:
            self.ha.close()
        # 先停传感器 MQTT 订阅，再停宠物后台评估线程、关闭总线与数据库。
        if self.sensors is not None:
            self.sensors.close()
        # 先停宠物后台评估线程并取消事件订阅，再关闭总线与数据库。
        if self.pets is not None:
            self.pets.close()
        if self.camera_control is not None:
            self.camera_control.close()
        if self.event_bus is not None:
            self.event_bus.close()
        self.db.close()


_state: AppState | None = None


def get_state() -> AppState:
    """返回进程级 AppState 单例；首次访问时按 Settings.load() 装配。"""
    global _state
    if _state is None:
        from .bootstrap import build_state

        _state = build_state()
    return _state


def set_state(state: AppState | None) -> None:
    """替换进程级单例（测试可注入临时状态；传 None 清除）。"""
    global _state
    _state = state


# 请求级类型化依赖：路由用 ``st: StateDep`` 取代函数体内 ``st = get_state()``
StateDep = Annotated[AppState, Depends(get_state)]

__all__ = ["AppState", "StateDep", "get_state", "set_state", "_close_component"]
