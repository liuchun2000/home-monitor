"""结构类扩展点契约（1.2 新增）：流源 / 跟踪器 / 录像编码器。

与算法组件（detector/vlm/pose/face/notifier/face_gate）不同，这三类实现的是
「管道结构」而非「判定算法」，工厂签名也随构造上下文变化：

    stream        (settings, camera) -> StreamSource
    tracker       (settings, camera) -> Tracker
    clip_encoder  (settings, path, width, height, fps) -> ClipEncoder

第三方插件请从 ``camwatch.plugins`` 导入这些协议；三者均为鸭子类型（``Protocol``），
不需要继承，也不强制实现 ``close()`` 之外的其它生命周期钩子——``StreamSource`` 与
``ClipEncoder`` 的 ``close()`` 由宿主在停止/收尾时调用。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ..vision.detector import Detection

__all__ = ["StreamSource", "Tracker", "ClipEncoder"]


@runtime_checkable
class StreamSource(Protocol):
    """摄像头流源：提供最新帧与健康观测（替代内置 ``VideoStream``）。

    约定：
      - ``read(*, latest=True) -> frame | None``：返回 BGR 帧，无新帧/失败返回 None；
      - ``health() -> dict``（也兼容 ``@property health``，内置 ``VideoStream`` 即属性形式）：
        至少含 ``reconnects`` / ``last_frame_age_s`` 等键（缺失按 0）；
        宿主会把它同步到 ``/api/status``，并读取 ``buffer_s``/延迟队列等可选键；
      - ``close() -> None``：停止取帧并释放连接；
      - 可选 ``ensure_fresh(max_age_s)``：宿主在需要时调用（缺失则跳过）。
    """

    def read(self, *, latest: bool = True) -> Any | None: ...

    def close(self) -> None: ...

    def health(self) -> dict[str, Any]: ...


@runtime_checkable
class Tracker(Protocol):
    """跨帧跟踪器：返回带 ``track_id`` 的 ``Detection`` 列表（替代内置 ByteTrack）。"""

    def track(self, frame: Any, *, persist: bool = True) -> list[Detection]: ...


@runtime_checkable
class ClipEncoder(Protocol):
    """事件录像编码器：把 BGR 帧流式写入临时片段（替代内置 ffmpeg 编码器）。"""

    def write(self, frame: Any) -> None: ...

    def close(self) -> None: ...
