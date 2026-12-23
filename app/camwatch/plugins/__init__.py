"""camwatch 公开插件契约（第三方扩展的稳定导入面）。

第三方包只需依赖 ``camwatch.plugins`` / ``camwatch.contracts`` 与 ``camwatch.registry``，
不要导入 ``camwatch.pipeline.*`` / ``camwatch.vision.*`` 等内部实现路径。

扩展方式（见 docs/PLUGIN_DEVELOPMENT.md）：

    # 第三方包 pyproject.toml
    [project.entry-points."camwatch.components"]
    detector.acme = "acme_camwatch:build_detector"

    # 第三方包代码
    from camwatch.plugins import Detector, Detection, SettingsView
    def build_detector(settings: SettingsView) -> Detector:
        return MyDetector(...)
    build_detector.camwatch_contract = "1.4"   # 也可声明在组件类上

工厂签名为 ``(settings, ...) -> component``；参数类型注解使用 ``SettingsView`` /
``CameraView`` 等只读视图协议（宿主实际传入的内部对象结构化满足这些视图），
避免直接依赖内部 ``Settings`` / ``Camera`` / ``Incident`` / ``NotificationPolicy`` 类。
组件可选实现 ``close() -> None``：应用关闭时 ``AppState.shutdown()`` 会对所有已装配
组件调用它（异常只记日志，不影响其它组件释放），建议释放模型、网络连接、后台线程等资源。

契约版本见 ``CONTRACT_VERSION``（单一定义源在 ``camwatch.registry``，此处 re-export）；
主版本变化表示不兼容的契约调整，次版本变化表示向后兼容新增（1.1 新增可选管理能力
``FaceLibrary``）。请在工厂函数或组件类上声明 ``camwatch_contract``，装配时由
``registry.check_contract`` 与 ``registry.check_shape`` 双重校验，不兼容的插件不会被装配。
"""

from __future__ import annotations

from ..contracts import (
    COMPONENT_KINDS,
    FACE_LIBRARY_METHODS,
    CameraView,
    ClipEncoder,
    ComponentKind,
    ConfigurableStreamSource,
    Detection,
    Detector,
    FaceAssessment,
    FaceAssessmentView,
    FaceDecision,
    FaceGateContext,
    FaceGateDecision,
    FaceGateLog,
    FaceGatePolicy,
    FaceLibrary,
    FaceRecognizer,
    FaceRuleView,
    FallAssessment,
    IdentityAnchorView,
    IdentityDecisionView,
    IncidentView,
    NotificationPolicyView,
    Notifier,
    NotifyDecision,
    NotifyPolicy,
    PetIdentityResolver,
    PetObservationView,
    PoseEstimator,
    SettingsView,
    StreamHealthConfig,
    StreamSource,
    TrackableDetector,
    Tracker,
    VlmAnalyzer,
    VlmVerdict,
    decision_from_note,
    decision_from_rt,
    supports_face_library,
)
from ..registry import CONTRACT_VERSION, Factory
from .config import PLUGIN_ENV_PREFIX, PluginConfig, plugin_config, plugin_env_key

__all__ = [
    "CONTRACT_VERSION", "COMPONENT_KINDS", "ComponentKind", "Factory",
    "SettingsView", "CameraView", "IncidentView", "NotificationPolicyView",
    "Detector", "Detection", "TrackableDetector",
    "VlmAnalyzer", "VlmVerdict",
    "PoseEstimator", "FallAssessment",
    "FaceRecognizer", "FaceAssessment", "FaceAssessmentView", "FaceRuleView",
    "IdentityAnchorView", "IdentityDecisionView", "FaceLibrary", "FACE_LIBRARY_METHODS",
    "supports_face_library",
    "Notifier", "NotifyPolicy", "NotifyDecision",
    "FaceDecision", "FaceGateContext", "FaceGateDecision", "FaceGateLog",
    "FaceGatePolicy", "decision_from_note", "decision_from_rt",
    "PLUGIN_ENV_PREFIX", "PluginConfig", "plugin_config", "plugin_env_key",
    "StreamSource", "ConfigurableStreamSource", "StreamHealthConfig",
    "Tracker", "ClipEncoder",
    "PetObservationView", "PetIdentityResolver",
]
