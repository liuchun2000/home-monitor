"""按摄像头覆盖组件实现（契约 1.5）：`Camera.component_overrides` 校验与读取。

允许覆盖的组件类（共享全局模型/连接成本高、但每路视频差异大的组件）：
  ``stream`` / ``tracker`` / ``clip_encoder`` / ``pose`` / ``face`` / ``face_gate``。

语义：
  - 键为组件 kind，值为已安装的实现名（内置或 entry point），如
    ``{"stream": "acme", "face_gate": "demo"}``；
  - 未配置的 kind 回退全局 ``CAMWATCH_<KIND>_IMPL``（或内置默认）；
  - 校验在保存（API）与使用点各做一次：保存时非法直接 400；运行时构建失败则
    记录告警并回退全局实现，不让单路坏配置拖垮摄像头；
  - `component_overrides` 属于 Camera 模型字段（随摄像头 JSON 持久化），进入
    ``Supervisor._signature``，保存摄像头后既有 sync/重建路径即热生效（L1）。
"""

from __future__ import annotations

from typing import Any

__all__ = ["OVERRIDABLE_KINDS", "validate_camera_overrides", "camera_override"]

OVERRIDABLE_KINDS: tuple[str, ...] = (
    "stream", "tracker", "clip_encoder", "pose", "face", "face_gate",
)


def validate_camera_overrides(raw: Any) -> dict[str, str]:
    """校验摄像头级组件覆盖，返回规范化字典；非法键/空值/未知实现抛 ``ValueError``。"""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            f"component_overrides 应为 {{kind: impl}} 对象，实际为 {type(raw).__name__}"
        )
    from . import registry

    out: dict[str, str] = {}
    for key, value in raw.items():
        kind = str(key).strip().lower()
        if kind not in OVERRIDABLE_KINDS:
            raise ValueError(
                f"不支持按摄像头覆盖的组件 {key!r}；可用: {', '.join(OVERRIDABLE_KINDS)}"
            )
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"组件 {kind!r} 的覆盖实现名不能为空")
        name = value.strip().lower()
        try:
            registry.resolve_checked(kind, name)
        except Exception as exc:  # noqa: BLE001 - 统一转为配置错误供 API 返回 400
            raise ValueError(f"组件 {kind!r} 覆盖实现 {name!r} 不可用: {exc}") from exc
        out[kind] = name
    return out


def camera_override(camera: Any, kind: str) -> str:
    """读取摄像头某类组件的覆盖实现名；未配置/字段缺失返回空串。"""
    raw = getattr(camera, "component_overrides", None)
    if not isinstance(raw, dict):
        return ""
    value = raw.get(kind.lower())
    if not isinstance(value, str):
        return ""
    return value.strip().lower()
