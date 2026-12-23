"""组件注册点：内置实现 + 第三方包 entry_points 扩展点。

第三方无需修改 camwatch 代码即可替换检测器、VLM、姿态、人脸、通知器或人脸门控策略：

    # 第三方包的 pyproject.toml
    [project.entry-points."camwatch.components"]
    detector.acme = "acme_camwatch:build_detector"
    vlm.acme = "acme_camwatch:build_vlm"
    face_gate.acme = "acme_camwatch:build_face_gate"

    # 第三方包中的工厂函数，签名 (settings) -> 组件实例
    def build_detector(settings):
        return MyDetector(...)

    # 本项目 .env
    CAMWATCH_DETECTOR_IMPL=acme
    CAMWATCH_FACE_GATE_IMPL=acme

entry_points 名称约定为 `<kind>.<name>`，如 `detector.acme`。
resolve() 先查内置注册表，再查 entry_points；名称为空时使用 DEFAULT_IMPL 中的默认实现。
所有内置工厂都延迟导入重依赖，导入本模块不会加载 ultralytics / insightface / paho。
`face_gate` 为门控判定策略（契约见 camwatch.plugins.FaceGatePolicy），
与 `face`（人脸识别器）是两个独立扩展点。

公开插件契约统一从 `camwatch.plugins` 导入（re-export 本模块的 CONTRACT_VERSION），
第三方不要依赖 camwatch.pipeline.* / camwatch.vision.* 等内部实现路径。
组件可选实现 `close() -> None`，由 AppState.shutdown() 统一触发资源释放。

契约版本协商（P0-2）：第三方在工厂函数或组件类上声明 ``camwatch_contract = "1.1"``；
装配前由 ``check_contract`` 校验，不兼容的插件不会被构造实例，而是记入
``component_errors`` 并走既有降级路径。未声明在 1.x 期间按兼容处理并告警，
2.0 起改为拒绝。``preflight`` 默认不构造实例即可预检（--check 使用）；
``preflight(..., deep=True, args=...)`` 为显式 opt-in，构造后校验形状与宽松签名并释放。
"""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from .contracts import COMPONENT_KINDS, contract_methods

logger = logging.getLogger(__name__)

# 公开契约版本单一定义源（camwatch.plugins 从此 re-export，避免循环导入）
# 1.0 初始契约；1.1 拆 FaceLibrary 能力；1.2 结构组件 stream/tracker/clip_encoder；
# 1.3 通知策略 notify_policy（决定事件是否发布，与 notifier 发布通道正交）；
# 1.4 事件订阅扩展点 camwatch.events（事件落库后回调第三方 handler）。
# 1.5 契约校验深度（结构化校验报告/返回值轻量校验/熔断守卫）与多实现热插拔（向后兼容）。
CONTRACT_VERSION = "1.5"

ENTRY_POINT_GROUP = "camwatch.components"
Factory = Callable[..., Any]  # (settings, ...) -> 组件实例；参数随 kind 而定
_BUILTIN: dict[str, dict[str, Factory]] = {}

# 可插拔组件的默认实现名（与 .env.example 中的 *_impl 注释一致）
# 工厂参数的公开只读注解见 camwatch.contracts.SettingsView / CameraView。
# 算法组件（工厂签名 (settings) -> 实例）：detector/vlm/pose/face/notifier/face_gate/notify_policy
# 结构组件（1.2 新增，工厂签名随构造上下文变化）：
#   stream       工厂 (settings, camera) -> 流对象（read/close/health）
#   tracker      工厂 (settings, camera) -> 跟踪检测器（track(frame, *, persist=True)）
#   clip_encoder 工厂 (settings, path, width, height, fps) -> 编码器（write/close）
DEFAULT_IMPL: dict[str, str] = {
    "detector": "yolo",
    "vlm": "openai_compatible",
    "pose": "yolo",
    "face": "insightface",
    "notifier": "mqtt",
    "face_gate": "three_band",
    "notify_policy": "default",
    "stream": "video",
    "tracker": "yolo",
    "clip_encoder": "ffmpeg",
}


def register(kind: str, name: str, factory: Factory) -> None:
    """注册内置组件工厂（大小写不敏感），自动标注宿主契约版本。"""
    # 内置实现始终按当前宿主契约构建；第三方 entry_points 不经过此函数，
    # 因此其 camwatch_contract 声明（或缺失）可被 check_contract 真实识别。
    if getattr(factory, "camwatch_contract", None) is None:
        try:
            setattr(factory, "camwatch_contract", CONTRACT_VERSION)
        except (AttributeError, TypeError):
            pass
    _BUILTIN.setdefault(kind.lower(), {})[name.lower()] = factory


def plugin_allowlist() -> list[str]:
    """读取 ``CAMWATCH_PLUGIN_ALLOWLIST``（逗号分隔的入口名/前缀，``*`` 表示全部）。

    只约束第三方 entry_points，不影响内置实现；空值表示不限制。
    """
    raw = os.getenv("CAMWATCH_PLUGIN_ALLOWLIST", "")
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def entry_point_allowed(entry_name: str) -> bool:
    """检查 entry point 名是否被白名单放行（如 ``detector.acme`` / ``incident.*``）。"""
    tokens = plugin_allowlist()
    if not tokens:
        return True
    target = entry_name.strip().lower()
    for token in tokens:
        if token == "*" or token == target:
            return True
        if token.endswith(".*") and target.startswith(token[:-1]):
            return True
    return False


def _all_entry_points() -> Any:
    """未过滤的 entry_points（供来源信息查询/白名单拒绝原因使用）。"""
    try:
        return importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return ()


def _entry_points() -> Any:
    try:
        eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return ()
    return [ep for ep in eps if entry_point_allowed(str(getattr(ep, "name", "") or ""))]


def available(kind: str) -> list[str]:
    """列出某类组件当前可用的实现名（内置 + 第三方 entry_points）。"""
    k = kind.lower()
    names = set(_BUILTIN.get(k, {}))
    prefix = f"{k}."
    for ep in _entry_points():
        if ep.name.lower().startswith(prefix):
            names.add(ep.name[len(prefix):].lower())
    return sorted(names)


def resolve(kind: str, name: str | None, *, default: str | None = None) -> Factory:
    """返回组件工厂；未找到时抛 LookupError 并列出可用实现。"""
    key = (name or default or "").strip().lower()
    if not key:
        raise LookupError(f"未指定 {kind} 实现，且没有默认值")
    factory = _BUILTIN.get(kind.lower(), {}).get(key)
    blocked = False
    target = f"{kind.lower()}.{key}"
    if factory is None:
        for ep in _all_entry_points():
            if str(getattr(ep, "name", "")).lower() == target:
                if not entry_point_allowed(target):
                    blocked = True
                    continue
                factory = ep.load()
                break
    if factory is None:
        hint = (
            f"；入口 {target} 被 CAMWATCH_PLUGIN_ALLOWLIST 排除"
            if blocked else ""
        )
        raise LookupError(
            f"未找到 {kind} 实现 {key!r}；可用: {', '.join(available(kind)) or '无'}。"
            f"第三方包可通过 {ENTRY_POINT_GROUP} 的 {kind}.{key} 注册{hint}"
        )
    return factory


@dataclass(frozen=True)
class ComponentSource:
    """组件实现来源审计信息（内置 / 第三方发行包，供健康接口与 --check 展示）。"""

    kind: str
    name: str
    builtin: bool
    module: str
    distribution: str
    version: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "name": self.name,
            "builtin": self.builtin,
            "module": self.module,
            "distribution": self.distribution,
            "version": self.version,
        }


def component_source(kind: str, name: str | None = None) -> dict[str, Any]:
    """返回组件实现来源（内置工厂或第三方 entry point 所属发行包/模块）。"""
    k = kind.lower()
    chosen = (name or "").strip().lower() or DEFAULT_IMPL.get(k, "")
    factory = _BUILTIN.get(k, {}).get(chosen)
    if factory is not None:
        return ComponentSource(
            kind=k, name=chosen, builtin=True,
            module=str(getattr(factory, "__module__", "")),
            distribution="camwatch", version=CONTRACT_VERSION,
        ).as_dict()
    target = f"{k}.{chosen}"
    for ep in _all_entry_points():
        if str(getattr(ep, "name", "")).lower() != target:
            continue
        dist = getattr(ep, "dist", None)
        meta = getattr(dist, "metadata", None)
        dist_name = ""
        version = ""
        if meta is not None:
            try:
                dist_name = str(meta.get("Name") or "")
                version = str(getattr(dist, "version", "") or meta.get("Version") or "")
            except Exception:  # noqa: BLE001 - 元数据字段缺失不影响来源展示
                pass
        value = str(getattr(ep, "value", "") or "")
        module = value.split(":", 1)[0] if value else ""
        return ComponentSource(
            kind=k, name=chosen, builtin=False, module=module,
            distribution=dist_name, version=version,
        ).as_dict()
    return ComponentSource(
        kind=k, name=chosen, builtin=False, module="", distribution="", version=""
    ).as_dict()


class PluginContractError(RuntimeError):
    """插件声明的契约版本与宿主不兼容（装配前拒绝，不会构造实例）。"""

    def __init__(self, message: str, *, declared: str | None = None) -> None:
        super().__init__(message)
        self.declared = declared


def contract_of(obj: Any) -> str | None:
    """读取工厂函数或组件类/实例上的 ``camwatch_contract`` 声明。

    ``getattr`` 会自动回溯类属性，因此同时支持：
    ``build_detector.camwatch_contract = "1.1"`` 与
    ``class AcmeDetector: camwatch_contract = "1.1"``。
    """
    if obj is None:
        return None
    declared = getattr(obj, "camwatch_contract", None)
    if not isinstance(declared, str):
        return None
    declared = declared.strip()
    return declared or None


def _parse_version(text: str) -> tuple[int, int]:
    parts = text.strip().split(".")
    if len(parts) not in (2, 3):
        raise ValueError(f"应为 major.minor 形式，实际为 {text!r}")
    major, minor = int(parts[0]), int(parts[1])
    if major < 0 or minor < 0:
        raise ValueError(f"版本号不能为负: {text!r}")
    return major, minor


def check_contract(
    declared: str | None, host: str = CONTRACT_VERSION
) -> tuple[bool, str]:
    """校验插件声明的契约版本与宿主是否兼容，返回 ``(compatible, reason)``。

    规则（单主版本号整数比较）：
      - 主版本相同且次版本 <= 宿主次版本 → 兼容（如 1.0 / 1.1 对宿主 1.1）
      - 主版本相同但次版本 > 宿主次版本 → 不兼容（插件用了宿主还没有的能力，需升级 camwatch）
      - 主版本不同（含 0.x / 2.x）→ 不兼容
      - 未声明 → 1.x 期间按兼容处理并告警，2.0 起改为拒绝
    """
    if declared is None:
        return True, "未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）"
    try:
        major, minor = _parse_version(declared)
        host_major, host_minor = _parse_version(host)
    except ValueError as exc:
        return False, f"契约版本声明非法: {exc}"
    if major != host_major:
        return False, (
            f"主版本不兼容：插件声明契约 {declared}，宿主契约为 {host}；"
            "请升级 camwatch 或让插件适配当前契约"
        )
    if minor > host_minor:
        return False, (
            f"插件按更新的契约 {declared} 构建，当前宿主仅支持 {host}；请升级 camwatch"
        )
    return True, f"契约 {declared} 兼容宿主 {host}"


# 装配期结构契约：每类组件必须提供的成员名，由 camwatch.contracts 中的 Protocol
# 自动派生（单一定义源），避免两份手工清单漂移。
# camwatch_contract 只是字符串声明协商，挡不住「工厂返回错误形状对象」的插件：
# 这类插件过去会被装配成功、/api/health 也显示第三方实现名，直到 worker 运行期才
# 被 try/except 吞成空结果（静默失效）。这里在构造后做一次轻量鸭子类型校验，
# 让坏插件在装配期就被拒绝并走既有降级路径。
COMPONENT_METHODS: dict[str, tuple[str, ...]] = {
    kind: contract_methods(kind) for kind in COMPONENT_KINDS
}

# 内置 VideoStream.health 是 @property（dict），宿主 SharedFrameSource._stream_health
# 同时兼容属性与方法两种形式；契约校验须与宿主的实际调用方式保持一致。
COMPONENT_ATTR_OR_METHOD: dict[str, tuple[str, ...]] = {"stream": ("health",)}

# 宿主实际调用形式：method -> (最少位置参数, 必传关键字参数)。
# 用于宽松签名校验：只要 inspect.signature.bind 能按宿主调用形式绑定即通过，
# 兼容 *args / **kwargs 与默认值，不要求签名与 Protocol 完全一致。
CallShape = tuple[int, tuple[str, ...]]
HOST_CALL_SHAPES: dict[str, dict[str, CallShape]] = {
    "detector": {"detect": (1, ())},
    "vlm": {"analyze": (3, ("verdict_key", "verdict_value", "confidence_key",
                           "confidence_threshold", "reference_frames"))},
    "pose": {"estimate": (1, ("boxes",))},
    "face": {"recognize": (1, ())},
    "notifier": {"publish": (1, ()), "close": (0, ())},
    "face_gate": {"decide": (1, ())},
    "notify_policy": {"bind": (1, ()), "decide": (2, ()), "flush_due": (0, ()),
                      "describe": (2, ()), "close": (0, ())},
    "stream": {"read": (0, ("latest",)), "health": (0, ()), "close": (0, ())},
    "tracker": {"track": (1, ())},
    "clip_encoder": {"write": (1, ()), "close": (0, ())},
}


def _signature_problem(method: Any, shape: CallShape) -> str | None:
    """按宿主调用形式试绑定签名；无法内省时宽容放行。"""
    min_pos, required_kw = shape
    try:
        sig = inspect.signature(method)
    except (TypeError, ValueError):
        return None
    try:
        sig.bind(*([None] * min_pos), **{k: None for k in required_kw})
    except TypeError as exc:
        return str(exc)
    return None


def check_shape(
    kind: str, comp: Any, *, name: str | None = None, check_signatures: bool = True
) -> tuple[bool, str]:
    """校验组件实例是否具备该 kind 要求的契约成员与可调用签名，返回 ``(ok, reason)``。

    默认要求成员存在且可调用；``COMPONENT_ATTR_OR_METHOD`` 中的成员额外允许
    dict 属性形式（如 ``VideoStream.health``）。``check_signatures=True`` 时按
    ``HOST_CALL_SHAPES`` 做宽松签名检查（允许 ``*args`` / ``**kwargs`` 与默认值），
    不强制完整注解或返回值类型；未登记的 kind 不做校验，便于 ``register()``
    自定义类型继续可用。
    """
    k = kind.lower()
    required = COMPONENT_METHODS.get(k)
    if not required:
        return True, ""
    if comp is None:
        return False, f"{kind} 工厂返回 None，不能作为组件使用"
    attr_or_method = set(COMPONENT_ATTR_OR_METHOD.get(k, ()))
    missing = [
        m for m in required
        if not (
            callable(getattr(comp, m, None))
            or (m in attr_or_method and isinstance(getattr(comp, m, None), Mapping))
        )
    ]
    label = name or kind
    if missing:
        return False, (
            f"{kind} 实现 {label!r} 返回 {type(comp).__name__}，缺少契约方法 "
            f"{', '.join(missing)}；请实现 camwatch.plugins 中对应的 Protocol"
        )
    if check_signatures:
        bad: list[str] = []
        for method, shape in HOST_CALL_SHAPES.get(k, {}).items():
            member = getattr(comp, method, None)
            if not callable(member):
                continue  # 属性形式（如 health）已在上一步通过
            problem = _signature_problem(member, shape)
            if problem is not None:
                bad.append(f"{method}(): {problem}")
                continue
            if _is_async_callable(member):
                bad.append(f"{method}(): 必须是同步函数（async def 返回协程对象）")
        for method in required:
            member = getattr(comp, method, None)
            if callable(member) and _is_async_callable(member) and not any(
                item.startswith(f"{method}():") for item in bad
            ):
                bad.append(f"{method}(): 必须是同步函数（async def 返回协程对象）")
        if bad:
            return False, (
                f"{kind} 实现 {label!r} 返回 {type(comp).__name__}，契约方法签名不兼容: "
                f"{'; '.join(bad)}；请实现 camwatch.plugins 中对应的 Protocol"
            )
    return True, ""


def _close_rejected(comp: Any) -> None:
    """装配期拒绝组件时调用可选 close()，失败不覆盖真正的拒绝原因。"""
    close = getattr(comp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - 拒绝阶段关闭失败不覆盖契约错误
            pass


@dataclass(frozen=True)
class ResolvedComponent:
    """解析与契约校验的结果（不构造实例）。"""

    kind: str
    name: str
    factory: Factory
    contract: str | None  # 工厂声明的契约版本；None=未声明


def resolve_checked(
    kind: str, name: str | None, *, default: str | None = None
) -> ResolvedComponent:
    """解析工厂并校验契约版本，返回元信息；**不构造实例**。

    这是契约解析与校验的唯一入口：``preflight`` / ``build_component_info`` /
    ``api.bootstrap`` 均复用它，避免各处重复实现导致语义漂移。
    契约不兼容抛 ``PluginContractError``（附带 ``declared`` 供预检展示）。
    """
    default_name = (default or "").strip().lower() or DEFAULT_IMPL.get(kind.lower(), "")
    chosen = (name or "").strip().lower() or default_name
    factory = resolve(kind, name, default=default_name)
    declared = contract_of(factory)
    ok, reason = check_contract(declared)
    if not ok:
        raise PluginContractError(
            f"{kind} 实现 {chosen!r} 契约不兼容: {reason}", declared=declared
        )
    return ResolvedComponent(kind.lower(), chosen, factory, declared)


def validate_component(
    kind: str, comp: Any, *, name: str | None = None, contract: str | None = None,
    deep: bool = True,
) -> Any:
    """统一结构化契约校验（契约 1.5）：返回 ``validation.ValidationReport``。

    校验维度：
      - 契约版本协商（传入 ``contract`` 时）：不兼容记 error；
      - 必需成员存在且可调用（``stream.health`` 允许 dict 属性形式）；
      - ``deep=True`` 时追加宽松签名校验（按宿主实际调用形式 bind）与「必须为同步
        函数」约束（宿主同步调用，``async def`` 会返回协程对象而被静默丢弃）。
    报告 ``ok=False`` 时装配期应走既有降级路径；``/api/health`` 与 ``--check`` 直接
    展示 ``report.as_dict()``。
    """
    from .validation import ValidationIssue, ValidationReport

    k = kind.lower()
    label = name or k
    issues: list[ValidationIssue] = []
    if contract is not None:
        ok_contract, reason = check_contract(contract)
        if not ok_contract:
            issues.append(ValidationIssue("contract_version", "", "error", reason))
    required = COMPONENT_METHODS.get(k, ())
    if required:
        if comp is None:
            issues.append(ValidationIssue(
                "component_none", "", "error",
                f"{kind} 工厂返回 None，不能作为组件使用",
            ))
        else:
            attr_or_method = set(COMPONENT_ATTR_OR_METHOD.get(k, ()))
            reported: set[str] = set()
            for member_name in required:
                member = getattr(comp, member_name, None)
                attr_ok = member_name in attr_or_method and isinstance(member, Mapping)
                if not (callable(member) or attr_ok):
                    issues.append(ValidationIssue(
                        "missing_method", member_name, "error",
                        f"缺少契约方法 {member_name}（实际 {type(comp).__name__}）",
                    ))
                    reported.add(member_name)
                    continue
                if deep and callable(member) and _is_async_callable(member):
                    issues.append(ValidationIssue(
                        "async_method", member_name, "error",
                        f"{member_name}() 必须是同步函数（宿主同步调用，async def 返回协程对象）",
                    ))
                    reported.add(member_name)
            if deep:
                for method_name, shape in HOST_CALL_SHAPES.get(k, {}).items():
                    member = getattr(comp, method_name, None)
                    if not callable(member):
                        continue
                    problem = _signature_problem(member, shape)
                    if problem is not None:
                        issues.append(ValidationIssue(
                            "signature", method_name, "error", f"{method_name}(): {problem}"
                        ))
                    elif method_name not in reported and _is_async_callable(member):
                        issues.append(ValidationIssue(
                            "async_method", method_name, "error",
                            f"{method_name}() 必须是同步函数（宿主同步调用，async def 返回协程对象）",
                        ))
    error_issues = [i for i in issues if i.severity == "error"]
    ok = not error_issues
    return ValidationReport(
        kind=k, name=label, contract=contract, ok=ok,
        status="ok" if ok else "degraded", issues=tuple(issues), deep=deep,
    )


def _is_async_callable(member: Any) -> bool:
    """判断成员是否为 async def（含绑定方法/偏函数包装）。"""
    try:
        if inspect.iscoroutinefunction(member):
            return True
        func = getattr(member, "__func__", None)
        return bool(func is not None and inspect.iscoroutinefunction(func))
    except Exception:  # noqa: BLE001 - 内省失败按同步处理
        return False


def preflight(
    kind: str, name: str | None, *, deep: bool = False, args: tuple[Any, ...] = ()
) -> dict[str, Any]:
    """预检某类组件的实现是否可解析且契约兼容（供 --check 使用）。

    默认**不构造实例**，避免触发重依赖与模型加载；``deep=True`` 为显式 opt-in：
    按调用方提供的 ``args`` 构造组件、执行 ``check_shape``（含宽松签名检查），
    并调用可选 ``close()`` 释放资源。构造失败或形状不兼容时返回 ``compatible=False``。
    """
    chosen = (name or "").strip().lower() or DEFAULT_IMPL.get(kind.lower(), "")
    try:
        info = resolve_checked(kind, name, default=DEFAULT_IMPL.get(kind.lower()))
    except LookupError as exc:
        return {"kind": kind.lower(), "name": chosen, "contract": None,
                "compatible": False, "reason": str(exc)}
    except PluginContractError as exc:
        return {"kind": kind.lower(), "name": chosen, "contract": exc.declared,
                "compatible": False, "reason": str(exc)}
    result: dict[str, Any] = {
        "kind": info.kind, "name": info.name, "contract": info.contract,
        "compatible": True, "reason": check_contract(info.contract)[1], "deep": deep,
        "source": component_source(info.kind, info.name),
    }
    if deep:
        comp: Any = None
        try:
            comp = info.factory(*args)
            report = validate_component(
                info.kind, comp, name=info.name, contract=info.contract, deep=True
            )
            result["validation"] = report.as_dict()
            if not report.ok:
                errors = [i for i in report.issues if i.severity == "error"]
                detail = "；".join(
                    f"{i.method or '契约'}: {i.message}" for i in errors
                )
                if any(i.code in ("signature", "async_method") for i in errors):
                    reason = f"契约结构不兼容（契约方法签名不兼容）: {detail}"
                else:
                    reason = f"契约结构不兼容: {detail}"
                result.update(compatible=False, reason=reason)
        except Exception as exc:  # noqa: BLE001 - 深预检需将构造异常如实回报
            result.update(compatible=False, reason=f"构造失败: {exc}")
        finally:
            if comp is not None:
                _close_rejected(comp)
    return result


def build_component_info(
    kind: str, name: str | None, *args: Any, default: str | None = None,
    wrap_guard: bool = False, guard_kwargs: dict[str, Any] | None = None,
) -> tuple[Any, str | None, str]:
    """解析、校验契约并调用工厂，返回 ``(组件实例, 声明的契约版本或 None, 实现名)``。

    工厂签名按 kind 约定（前七类 ``(settings)``；``stream``/``tracker`` 为
    ``(settings, camera)``；``clip_encoder`` 为 ``(settings, path, width, height, fps)``）。
    契约不兼容抛 ``PluginContractError`` 且**不构造实例**；若工厂未声明而组件实例声明了
    不兼容契约，则先调用可选 ``close()`` 再拒绝。构造后还会按 ``check_shape`` 校验该
    kind 必需的方法与宽松签名，形状不兼容同样先 ``close()`` 再抛 ``PluginContractError``
    （由 ``api.bootstrap`` 记入 component_errors 并走既有降级）。未声明契约时返回
    ``None`` 并告警一次（1.x 期间按兼容处理，2.0 起改为拒绝）。
    """
    info = resolve_checked(kind, name, default=default)
    comp = info.factory(*args)
    instance_contract = contract_of(comp)
    declared: str | None
    if instance_contract is not None and instance_contract != info.contract:
        ok, reason = check_contract(instance_contract)
        if not ok:
            _close_rejected(comp)
            raise PluginContractError(
                f"{kind} 实现 {info.name!r} 契约不兼容: {reason}",
                declared=instance_contract,
            )
        declared = instance_contract
    else:
        declared = info.contract
    # 结构契约校验：版本协商只保证「声明兼容」，形状不兼容的组件必须在装配期拒绝，
    # 否则会静默生效到运行期才被 worker 的兜底吞掉（errors 为空、impls 却是第三方名）。
    shape_ok, shape_reason = check_shape(info.kind, comp, name=info.name)
    if not shape_ok:
        _close_rejected(comp)
        raise PluginContractError(
            f"{kind} 实现 {info.name!r} 契约结构不兼容: {shape_reason}",
            declared=declared,
        )
    if declared is None:
        logger.warning(
            "%s 实现 %r 未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）",
            info.kind, info.name,
        )
    if wrap_guard:
        from .guards import guard_component

        comp = guard_component(
            info.kind, comp, name=info.name, contract=declared, **(guard_kwargs or {})
        )
    return comp, declared, info.name


def build_component(
    kind: str, name: str | None, *args: Any, default: str | None = None,
    wrap_guard: bool = False, guard_kwargs: dict[str, Any] | None = None,
) -> tuple[Any, str | None]:
    """兼容入口：返回 ``(组件实例, 声明的契约版本或 None)``。

    契约解析、校验与告警统一由 ``build_component_info`` 承担；``wrap_guard=True``
    时返回组件守卫代理（运行期熔断/返回值校验）。
    """
    comp, declared, _ = build_component_info(
        kind, name, *args, default=default,
        wrap_guard=wrap_guard, guard_kwargs=guard_kwargs,
    )
    return comp, declared


def _build_yolo_detector(settings: Any) -> Any:
    """默认检测器：延迟导入 ultralytics，未安装 vision extras 时才报错。"""
    from .vision.detector import YoloDetector

    return YoloDetector(
        settings.yolo_model, settings.yolo_conf, settings.yolo_iou, settings.yolo_device
    )


def _build_vlm_client(settings: Any) -> Any:
    """默认 VLM：OpenAI 兼容 HTTP 客户端。"""
    from .vision.vlm import VlmClient

    return VlmClient(
        settings.vlm_base_url, settings.vlm_api_key, settings.vlm_model, settings.vlm_timeout_s,
        settings.jpeg_quality,
        context_tokens=settings.vlm_context_tokens,
        tokens_per_image=settings.vlm_tokens_per_image,
        prompt_tokens=settings.vlm_prompt_tokens,
        output_reserve_tokens=settings.vlm_output_reserve_tokens,
        context_overflow_retries=settings.vlm_context_overflow_retries,
        response_format=settings.vlm_response_format,
    )


def _build_yolo_pose(settings: Any) -> Any:
    """默认姿态估计：延迟导入 ultralytics。"""
    from .vision.pose import YoloPoseEstimator

    return YoloPoseEstimator(
        settings.pose_model,
        settings.pose_conf,
        settings.pose_device,
        fall_threshold=settings.pose_fall_threshold,
        use_roi=settings.roi_enabled,
        roi_pad=settings.roi_pad,
        roi_min_gain_ratio=settings.roi_min_gain_ratio,
    )


def _build_insightface(settings: Any) -> Any:
    """默认人脸比对：先确认可选依赖已安装，再延迟构造识别器。"""
    import insightface  # noqa: F401
    import onnxruntime  # noqa: F401

    from .vision.face import InsightFaceRecognizer

    return InsightFaceRecognizer(
        settings.face_dir,
        threshold=settings.face_threshold,
        model_name=settings.face_model,
        det_size=settings.face_det_size,
        min_face_px=settings.face_min_px,
        det_threshold=settings.face_det_threshold,
        min_similarity=settings.face_min_similarity,
        use_roi=settings.roi_enabled,
        roi_pad=settings.roi_pad,
        roi_min_gain_ratio=settings.roi_min_gain_ratio,
        roi_min_side=settings.roi_min_side,
        roi_max_scale=settings.roi_max_scale,
        roi_face_boost=settings.roi_face_boost,
        roi_face_boost_min_side=settings.roi_face_boost_min_side,
        roi_face_boost_max_scale=settings.roi_face_boost_max_scale,
        roi_face_boost_trigger_px=settings.roi_face_boost_trigger_px,
    )


def _build_mqtt_notifier(settings: Any) -> Any:
    """默认通知器：未启用或依赖缺失时由 build_notifier 返回 NoopNotifier。"""
    from .notify import build_notifier

    return build_notifier(settings)


def _build_ha_notifier(settings: Any) -> Any:
    """M7 Home Assistant 服务通知通道：URL/TOKEN 未配置时返回 NoopNotifier。"""
    from .ha import build_ha_notifier

    return build_ha_notifier(settings)


def _build_three_band_gate(settings: Any) -> Any:
    """默认人脸门控策略：三档分区（不依赖重视觉库）。"""
    from .pipeline.worker_parts._gate_policy import ThreeBandPolicy

    return ThreeBandPolicy()


def _build_default_notify_policy(settings: Any) -> Any:
    """默认通知策略：静默时段 + 去重聚合 + critical 穿透（等价拆分前内联实现）。"""
    from .notify_policy import DefaultNotifyPolicy

    return DefaultNotifyPolicy()


def _build_video_stream(settings: Any, camera: Any) -> Any:
    """默认流源：内置 VideoStream（等价于拆分前 _default_stream 的构造参数）。"""
    from .streaming.source import VideoStream, resolve_url

    url = resolve_url(
        camera.pull_url,
        camera.source_type,
        settings.media_rtsp_base,
        camera.ingest_path,
    )
    max_age = getattr(camera, "stream_max_age_s", None)
    if max_age is None:
        max_age = settings.stream_max_age_s
    return VideoStream(
        url,
        target_width=settings.frame_width,
        max_age_s=float(max_age),
        max_consecutive_failures=settings.stream_max_consecutive_failures,
        failure_burst=settings.stream_failure_burst,
        failure_window_s=settings.stream_failure_window_s,
        frozen_timeout_s=settings.stream_frozen_timeout_s,
    )


def _build_yolo_tracker(settings: Any, camera: Any) -> Any:
    """默认跟踪检测器：每路独立 YoloDetector（ByteTrack 的 persist 状态在模型实例内）。"""
    from .vision.detector import YoloDetector

    return YoloDetector(settings.yolo_model, settings.yolo_conf, settings.yolo_iou, settings.yolo_device)


def _build_ffmpeg_encoder(
    settings: Any, path: Any, width: int, height: int, fps: int
) -> Any:
    """默认录像编码器：ffmpeg rawvideo → libx264 mp4。"""
    from .recording import FfmpegClipEncoder

    return FfmpegClipEncoder(
        path, width, height, fps, ffmpeg_bin=str(settings.ffmpeg_bin or "ffmpeg")
    )


register("detector", "yolo", _build_yolo_detector)
register("vlm", "openai_compatible", _build_vlm_client)
register("pose", "yolo", _build_yolo_pose)
register("face", "insightface", _build_insightface)
register("notifier", "mqtt", _build_mqtt_notifier)
register("notifier", "ha", _build_ha_notifier)
register("face_gate", "three_band", _build_three_band_gate)
register("notify_policy", "default", _build_default_notify_policy)
register("stream", "video", _build_video_stream)
register("tracker", "yolo", _build_yolo_tracker)
register("clip_encoder", "ffmpeg", _build_ffmpeg_encoder)


def parse_component_impls(settings: Any, kind: str) -> list[str]:
    """解析 ``CAMWATCH_<KIND>_IMPLS``（逗号分隔有序多实现，用于故障转移链）。

    空配置返回 ``[]``；非空时与同 kind 的单实现 ``<kind>_impl`` 互斥（同时配置抛
    ``ValueError``）；空项/重复项报错。notifier 的多通道沿用 ``notify.parse_notifier_impls``
    （语义为 fan-out，其余 kind 为 failover 有序链）。
    """
    k = kind.lower()
    raw = str(getattr(settings, f"{k}_impls", "") or "").strip()
    single = str(getattr(settings, f"{k}_impl", "") or "").strip()
    if raw and single:
        raise ValueError(
            f"CAMWATCH_{k.upper()}_IMPL 与 CAMWATCH_{k.upper()}_IMPLS 互斥，请只配置一个"
        )
    if not raw:
        return []
    parts = [part.strip().lower() for part in raw.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"CAMWATCH_{k.upper()}_IMPLS 含空实现名: {raw!r}")
    names: list[str] = []
    for part in parts:
        if part in names:
            raise ValueError(f"CAMWATCH_{k.upper()}_IMPLS 含重复实现 {part!r}")
        names.append(part)
    return names
