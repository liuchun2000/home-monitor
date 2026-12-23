"""人脸数据模型与公开协议（FaceAssessment / FaceRecognizer）。

契约定义已迁至 ``camwatch.contracts``；本模块 re-export 保持内部历史导入兼容。
"""

from __future__ import annotations

import logging

from ...contracts import FaceAssessment, FaceRecognizer

# 保持拆分前 logger 名不变：按 logger 名挂 handler 的调用方依赖它。
logger = logging.getLogger("camwatch.vision.face")

__all__ = ["FaceAssessment", "FaceRecognizer", "logger"]
