"""camwatch 官方示例插件包。

演示三个 entry_points 扩展点（detector / notifier / face_gate）与契约版本声明。
所有工厂签名为 ``(settings) -> component``，并在工厂函数上声明
``camwatch_contract = "1.1"``；组件类上同样标注，便于第三方按需选择声明位置。
"""

from __future__ import annotations

import os
from typing import Any

from .detector import FrameDeltaDetector
from .face_gate import PassThroughGate
from .notifier import JsonlNotifier

CONTRACT = "1.1"

__all__ = [
    "CONTRACT",
    "FrameDeltaDetector",
    "JsonlNotifier",
    "PassThroughGate",
    "build_detector",
    "build_face_gate",
    "build_notifier",
]


def build_detector(settings: Any) -> FrameDeltaDetector:
    return FrameDeltaDetector(threshold=float(os.getenv("DEMO_DETECTOR_THRESHOLD", "0.02")))


def build_notifier(settings: Any) -> JsonlNotifier:
    return JsonlNotifier(out_path=os.getenv("DEMO_PLUGIN_OUT") or None)


def build_face_gate(settings: Any) -> PassThroughGate:
    return PassThroughGate()


# 契约版本声明：camwatch.registry.contract_of 读取工厂或组件类的该属性，
# 装配前由 check_contract 校验；不兼容的插件会被拒绝，不会构造实例。
build_detector.camwatch_contract = CONTRACT  # type: ignore[attr-defined]
build_notifier.camwatch_contract = CONTRACT  # type: ignore[attr-defined]
build_face_gate.camwatch_contract = CONTRACT  # type: ignore[attr-defined]
