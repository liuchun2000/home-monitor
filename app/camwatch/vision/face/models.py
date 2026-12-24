"""人脸子包的契约导出面与 logger。

本模块不定义模型，只从 ``camwatch.contracts`` 导出 ``FaceAssessment`` 与
``FaceRecognizer``，供 ``camwatch.vision.face`` 内部模块导入。子包内统一从此处
取用，与直接导入 ``camwatch.contracts`` 得到的是同一对象，避免多处定义导致
``isinstance`` 判定漂移；第三方插件应依赖 ``camwatch.plugins``。

``logger`` 名称固定为 ``camwatch.vision.face``，便于按子包维度挂载 handler
的调用方（日志配置与测试）统一收集本子包日志。
"""

from __future__ import annotations

import logging

from ...contracts import FaceAssessment, FaceRecognizer

# 固定名称的 logger，供按名称挂 handler 的调用方定位本子包日志。
logger = logging.getLogger("camwatch.vision.face")

__all__ = ["FaceAssessment", "FaceRecognizer", "logger"]
