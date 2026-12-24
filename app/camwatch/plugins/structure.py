"""结构类扩展点契约：流源 / 跟踪器 / 录像编码器。

与算法组件（detector/vlm/pose/face/notifier/face_gate）不同，这三类承担
「管道结构」而非「判定算法」：工厂需要摄像头身份或录像目标路径等上下文才能
构造实例，因此签名比算法组件多出参数：

    stream        (settings, camera) -> StreamSource
    tracker       (settings, camera) -> Tracker
    clip_encoder  (settings, path, width, height, fps) -> ClipEncoder

协议与配置类型定义于 ``camwatch.contracts``，本模块导出供内部使用，
对外由 ``camwatch.plugins`` 统一发布。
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
