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

公开插件契约统一从 `camwatch.plugins` 导入（CONTRACT_VERSION 标明契约版本），
第三方不要依赖 camwatch.pipeline.* / camwatch.vision.* 等内部实现路径。
组件可选实现 `close() -> None`，由 AppState.shutdown() 统一触发资源释放。
"""

from __future__ import annotations

import importlib.metadata
from typing import Any, Callable

ENTRY_POINT_GROUP = "camwatch.components"
Factory = Callable[[Any], Any]
_BUILTIN: dict[str, dict[str, Factory]] = {}

# 六类可插拔组件的默认实现名（与 .env.example 中的 *_impl 注释一致）
DEFAULT_IMPL: dict[str, str] = {
    "detector": "yolo",
    "vlm": "openai_compatible",
    "pose": "yolo",
    "face": "insightface",
    "notifier": "mqtt",
    "face_gate": "three_band",
}


def register(kind: str, name: str, factory: Factory) -> None:
    """注册内置组件工厂（大小写不敏感）。"""
    _BUILTIN.setdefault(kind.lower(), {})[name.lower()] = factory


def _entry_points() -> Any:
    try:
        return importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception:  # noqa: BLE001 - 元数据损坏不该阻断启动
        return ()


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
    if factory is None:
        for ep in _entry_points():
            if ep.name.lower() == f"{kind.lower()}.{key}":
                factory = ep.load()
                break
    if factory is None:
        raise LookupError(
            f"未找到 {kind} 实现 {key!r}；可用: {', '.join(available(kind)) or '无'}。"
            f"第三方包可通过 {ENTRY_POINT_GROUP} 的 {kind}.{key} 注册"
        )
    return factory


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


def _build_three_band_gate(settings: Any) -> Any:
    """默认人脸门控策略：三档分区（不依赖重视觉库）。"""
    from .pipeline.worker_parts._gate_policy import ThreeBandPolicy

    return ThreeBandPolicy()


register("detector", "yolo", _build_yolo_detector)
register("vlm", "openai_compatible", _build_vlm_client)
register("pose", "yolo", _build_yolo_pose)
register("face", "insightface", _build_insightface)
register("notifier", "mqtt", _build_mqtt_notifier)
register("face_gate", "three_band", _build_three_band_gate)
