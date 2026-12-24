"""公开契约稳定层：单一定义源、只读视图与导入隔离。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from camwatch import contracts, plugins
from camwatch.config import Settings
from camwatch.models import Camera, Incident, NotificationPolicy

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "name",
    [
        "Detection", "Detector", "TrackableDetector",
        "VlmVerdict", "VlmAnalyzer",
        "FallAssessment", "PoseEstimator",
        "FaceAssessment", "FaceRecognizer", "FaceLibrary", "FACE_LIBRARY_METHODS",
        "supports_face_library",
        "Notifier", "NotifyDecision", "NotifyPolicy",
        "FaceDecision", "FaceGateContext", "FaceGateLog", "FaceGateDecision", "FaceGatePolicy",
        "FaceAssessmentView", "FaceRuleView", "IdentityAnchorView", "IdentityDecisionView",
        "decision_from_note", "decision_from_rt",
        "StreamSource", "ConfigurableStreamSource", "StreamHealthConfig",
        "Tracker", "ClipEncoder",
        "COMPONENT_KINDS", "ComponentKind",
    ],
)
def test_public_contracts_single_source(name: str) -> None:
    """camwatch.plugins 与 camwatch.contracts 导出的必须是同一对象。"""
    assert getattr(plugins, name) is getattr(contracts, name)


def test_internal_legacy_imports_share_identity() -> None:
    """内部导入面与 camwatch.contracts 导出同一契约对象，避免 isinstance 判定漂移。"""
    from camwatch.notify import Notifier
    from camwatch.notify_policy import NotifyDecision, NotifyPolicy
    from camwatch.plugins.face import FaceLibrary
    from camwatch.plugins.gate import FaceDecision, FaceGateContext, FaceGatePolicy
    from camwatch.plugins.structure import ClipEncoder, StreamSource, Tracker
    from camwatch.vision.detector import Detection, Detector, TrackableDetector
    from camwatch.vision.face.models import FaceAssessment, FaceRecognizer
    from camwatch.vision.pose import FallAssessment, PoseEstimator
    from camwatch.vision.vlm.models import VlmAnalyzer, VlmVerdict

    pairs: list[tuple[Any, Any]] = [
        (Notifier, contracts.Notifier),
        (NotifyDecision, contracts.NotifyDecision),
        (NotifyPolicy, contracts.NotifyPolicy),
        (FaceLibrary, contracts.FaceLibrary),
        (FaceDecision, contracts.FaceDecision),
        (FaceGateContext, contracts.FaceGateContext),
        (FaceGatePolicy, contracts.FaceGatePolicy),
        (ClipEncoder, contracts.ClipEncoder),
        (StreamSource, contracts.StreamSource),
        (Tracker, contracts.Tracker),
        (Detection, contracts.Detection),
        (Detector, contracts.Detector),
        (TrackableDetector, contracts.TrackableDetector),
        (FaceAssessment, contracts.FaceAssessment),
        (FaceRecognizer, contracts.FaceRecognizer),
        (FallAssessment, contracts.FallAssessment),
        (PoseEstimator, contracts.PoseEstimator),
        (VlmAnalyzer, contracts.VlmAnalyzer),
        (VlmVerdict, contracts.VlmVerdict),
    ]
    for legacy, canonical in pairs:
        assert legacy is canonical


def test_readonly_views_satisfied_by_host_models() -> None:
    """宿主实际传入工厂/组件的对象结构化满足只读视图，插件无需导入内部模型。"""
    settings = Settings()
    camera = Camera(space_id="s1", name="门口")
    incident = Incident(camera_id="c1", rule_id="r1", incident_type="fall", severity="high", title="t")
    policy = NotificationPolicy()

    assert isinstance(settings, plugins.SettingsView)
    assert isinstance(camera, plugins.CameraView)
    assert isinstance(incident, plugins.IncidentView)
    assert isinstance(policy, plugins.NotificationPolicyView)
    assert settings.db_path and isinstance(camera.pull_url, str)
    assert incident.id and policy.enabled is True


def test_component_methods_derived_from_protocols() -> None:
    """装配期成员清单与公开 Protocol 自动保持一致，杜绝两份手工清单漂移。"""
    from camwatch import registry

    assert set(registry.COMPONENT_METHODS) == set(contracts.COMPONENT_KINDS)
    for kind in contracts.COMPONENT_KINDS:
        assert registry.COMPONENT_METHODS[kind] == contracts.contract_methods(kind)
        proto = contracts.CONTRACT_PROTOCOLS[kind]
        public_attrs = {n for n in dir(proto) if not n.startswith("_")}
        # 只比较显式契约方法（排除 Protocol 自身的类属性）
        assert set(contracts.contract_methods(kind)) <= public_attrs


def test_protocol_new_method_automatically_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """协议新增方法后，自动派生的校验清单会拦住缺少该方法的实现。"""
    from typing import Protocol

    from camwatch import registry

    class ExtendedDetector(Protocol):
        def detect(self, frame: Any) -> list[Any]: ...
        def reset(self) -> None: ...

    class OldDetector:
        def detect(self, frame: Any) -> list[Any]:
            return []

    class NewDetector(OldDetector):
        def reset(self) -> None:
            pass

    monkeypatch.setitem(contracts.CONTRACT_PROTOCOLS, "detector", ExtendedDetector)
    monkeypatch.setitem(registry.COMPONENT_METHODS, "detector", contracts.contract_methods("detector"))
    assert "reset" in registry.COMPONENT_METHODS["detector"]
    ok, reason = registry.check_shape("detector", OldDetector(), name="old")
    assert ok is False and "reset" in reason
    assert registry.check_shape("detector", NewDetector(), name="new")[0] is True


def test_host_call_shapes_and_return_validators_aligned_with_protocols() -> None:
    """调用形状与返回值校验器与 Protocol 同步：新增契约方法必须显式登记，避免静默漂移。

    HOST_CALL_SHAPES 描述宿主实际传参形式（常比 Protocol 默认值更严格），
    RETURN_VALIDATORS 是运行期 duck-typing 校验，两者都不能从 Protocol 签名自动派生，
    因此用本守门测试保证与单一定义源一致。
    """
    import inspect

    from camwatch import registry
    from camwatch.validation import RETURN_VALIDATORS

    # 这些生命周期/无返回值方法不需要返回值校验，允许在 RETURN_VALIDATORS 中缺席。
    no_return_methods = frozenset({"close", "bind", "write"})
    assert set(registry.HOST_CALL_SHAPES) == set(contracts.COMPONENT_KINDS)
    assert set(RETURN_VALIDATORS) == set(contracts.COMPONENT_KINDS)
    for kind in contracts.COMPONENT_KINDS:
        methods = set(contracts.contract_methods(kind))
        shapes = registry.HOST_CALL_SHAPES[kind]
        validators = RETURN_VALIDATORS[kind]
        assert set(shapes) == methods, f"{kind} 调用形状与契约方法不一致，请同步登记"
        assert set(validators) - methods <= {"track"}, f"{kind} 返回值校验含非契约方法"
        assert methods - set(validators) <= no_return_methods, (
            f"{kind} 新增契约方法未登记返回值校验，请同步检查 RETURN_VALIDATORS"
        )
        proto = contracts.CONTRACT_PROTOCOLS[kind]
        for method, (min_pos, required_kw) in shapes.items():
            sig = inspect.signature(getattr(proto, method))
            sig.bind(None, *([None] * min_pos), **{k: None for k in required_kw})


def test_contract_signatures_use_readonly_views() -> None:
    """通知相关契约签名只引用只读视图，不再暴露内部 Incident / NotificationPolicy 类。"""
    import typing

    pub = typing.get_type_hints(contracts.Notifier.publish)
    assert pub["incident"] is contracts.IncidentView
    bind = typing.get_type_hints(contracts.NotifyPolicy.bind)
    assert list(typing.get_args(bind["publish"])[0]) == [contracts.IncidentView]
    decide = typing.get_type_hints(contracts.NotifyPolicy.decide)
    assert decide["incident"] is contracts.IncidentView
    assert decide["policy"] is contracts.NotificationPolicyView
    describe = typing.get_type_hints(contracts.NotifyPolicy.describe)
    assert describe["policy"] is contracts.NotificationPolicyView
    # 宿主模型仍结构化满足扩展后的视图（新增 space_id 字段）
    incident = Incident(camera_id="c1", rule_id="r1", incident_type="fall",
                        severity="high", title="t", space_id="s1")
    assert isinstance(incident, contracts.IncidentView)
    assert incident.space_id == "s1"


def test_importing_plugins_does_not_pull_internal_packages() -> None:
    """稳定门面导入不触发内部实现包与可选重依赖的导入期副作用。"""
    code = (
        "import sys, camwatch.plugins, camwatch.contracts\n"
        "internal = [m for m in sys.modules if m.startswith(('camwatch.vision', "
        "'camwatch.pipeline', 'camwatch.notify', 'camwatch.streaming'))]\n"
        "assert not internal, internal\n"
        "assert not {'ultralytics', 'insightface', 'paho'} & set(sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, cwd=ROOT, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_face_gate_context_uses_public_views_not_any() -> None:
    """FaceGateContext 的 fa/hits/rule/settings/id_dec 均收敛为公开契约类型/只读视图。"""
    import typing

    from camwatch.models import EventRule
    from camwatch.vision.identity import AnchorState, IdentityDecision

    hints = typing.get_type_hints(contracts.FaceGateContext)
    assert hints["fa"] is contracts.FaceAssessmentView
    assert hints["hits"] == list[contracts.Detection]
    assert hints["rule"] is contracts.FaceRuleView
    assert hints["settings"] is contracts.SettingsView
    assert typing.get_args(hints["id_dec"]) == (contracts.IdentityDecisionView, type(None))
    for field in ("fa", "hits", "rule", "settings", "id_dec"):
        assert hints[field] is not Any, field

    rule = EventRule(name="陌生人", face_threshold=0.5)
    fa = contracts.FaceAssessment(faces=1, similarity=0.2)
    anchor = AnchorState(camera_id="c1", track_id=1, label="陌生人", kind="stranger")
    dec = IdentityDecision(kind="stranger", label="陌生人", source="anchor", anchor=anchor)
    assert isinstance(rule, plugins.FaceRuleView) and rule.face_threshold == 0.5
    assert isinstance(fa, plugins.FaceAssessmentView)
    assert isinstance(anchor, plugins.IdentityAnchorView)
    assert isinstance(dec, plugins.IdentityDecisionView)
    assert isinstance(Settings(), plugins.SettingsView)
