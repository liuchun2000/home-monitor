"""camwatch 公开插件契约（第三方扩展的稳定导入面）。

第三方包只需依赖 ``camwatch.plugins`` 与 ``camwatch.registry``，不要导入
``camwatch.pipeline.*`` / ``camwatch.vision.*`` 等内部实现路径。

扩展方式（见 docs/PLUGIN_DEVELOPMENT.md）：

    # 第三方包 pyproject.toml
    [project.entry-points."camwatch.components"]
    detector.acme = "acme_camwatch:build_detector"

    # 第三方包代码
    from camwatch.plugins import Detector, Detection
    def build_detector(settings):
        return MyDetector(...)
    build_detector.camwatch_contract = "1.1"   # 也可声明在组件类上

工厂签名为 ``(settings) -> component``。组件可选实现 ``close() -> None``：
应用关闭时 ``AppState.shutdown()`` 会对所有已装配组件调用它（异常只记日志，
不影响其它组件释放），建议释放模型、网络连接、后台线程等资源。

契约版本见 ``CONTRACT_VERSION``（单一定义源在 ``camwatch.registry``，此处 re-export）；
主版本变化表示不兼容的契约调整，次版本变化表示向后兼容新增（1.1 新增可选管理能力
``FaceLibrary``）。请在工厂函数或组件类上声明 ``camwatch_contract``，装配时会按
``registry.check_contract`` 校验，不兼容的插件不会被构造实例。
"""

from __future__ import annotations

from typing import Literal, TypeAlias

from ..notify import Notifier
from ..notify_policy import NotifyDecision, NotifyPolicy
from ..registry import CONTRACT_VERSION, Factory
from ..vision.detector import Detection, Detector, TrackableDetector

# 只导入契约定义子模块，避免门面导入触发 vision.face.__init__ 的
# skimage_compat 全局补丁与视觉客户端的导入期副作用。
from ..vision.face.models import FaceAssessment, FaceRecognizer
from ..vision.pose import FallAssessment, PoseEstimator
from ..vision.vlm.models import VlmAnalyzer, VlmVerdict
from .config import PLUGIN_ENV_PREFIX, PluginConfig, plugin_config, plugin_env_key
from .face import FaceLibrary, supports_face_library
from .gate import (
    FaceDecision,
    FaceGateContext,
    FaceGateDecision,
    FaceGateLog,
    FaceGatePolicy,
    decision_from_note,
    decision_from_rt,
)
from .structure import ClipEncoder, StreamSource, Tracker

ComponentKind: TypeAlias = Literal[
    "detector", "vlm", "pose", "face", "notifier", "face_gate", "notify_policy",
    "stream", "tracker", "clip_encoder",
]
COMPONENT_KINDS: tuple[ComponentKind, ...] = (
    "detector", "vlm", "pose", "face", "notifier", "face_gate", "notify_policy",
    "stream", "tracker", "clip_encoder",
)

__all__ = [
    "CONTRACT_VERSION", "COMPONENT_KINDS", "ComponentKind", "Factory",
    "Detector", "Detection", "TrackableDetector",
    "VlmAnalyzer", "VlmVerdict",
    "PoseEstimator", "FallAssessment",
    "FaceRecognizer", "FaceAssessment", "FaceLibrary", "supports_face_library",
    "Notifier", "NotifyPolicy", "NotifyDecision",
    "FaceDecision", "FaceGateContext", "FaceGateDecision", "FaceGateLog",
    "FaceGatePolicy", "decision_from_note", "decision_from_rt",
    "PLUGIN_ENV_PREFIX", "PluginConfig", "plugin_config", "plugin_env_key",
    "StreamSource", "Tracker", "ClipEncoder",
]
