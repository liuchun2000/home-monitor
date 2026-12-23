"""结构类扩展点契约（1.2 新增）：流源 / 跟踪器 / 录像编码器。

与算法组件（detector/vlm/pose/face/notifier/face_gate）不同，这三类实现的是
「管道结构」而非「判定算法」，工厂签名也随构造上下文变化：

    stream        (settings, camera) -> StreamSource
    tracker       (settings, camera) -> Tracker
    clip_encoder  (settings, path, width, height, fps) -> ClipEncoder

契约定义已迁至 ``camwatch.contracts``；本模块 re-export 保持既有公开导入路径。
"""

from __future__ import annotations

from ..contracts import (
    ClipEncoder,
    ConfigurableStreamSource,
    StreamHealthConfig,
    StreamSource,
    Tracker,
)

__all__ = [
    "StreamSource", "ConfigurableStreamSource", "StreamHealthConfig",
    "Tracker", "ClipEncoder",
]
