"""D 组：事件触发录像（D1/D2）与保留策略。

为什么做在应用侧而不是 mediamtx 的 ``record: yes``：
  用户明确只要「事件触发片段」，不要 7×24 连续录像；事件语义只有应用知道。

生命周期：
  1. 门控通过（``sampler.py``）立即 ``start()``：此时还没送 VLM（排队/推理可达 15–120s），
     等事件落库再录已经晚了；
  2. 触发前 ``clip_pre_s`` 秒取自主环 ``FrameRing``（主环全尺寸帧，默认 640px 宽），
     不足/不可用时用 worker 共享帧源补；
  3. 触发后按 ``clip_fps`` 从 worker 共享帧源取最新帧，录到触发后 ``clip_post_s`` 秒；
     事件落库 ``bind()`` 后再补 ``clip_tail_s`` 秒提前收尾，最长 ``clip_max_s`` 秒；
  4. ffmpeg rawvideo pipe → libx264（ultrafast/crf28）→ mp4 临时文件；
  5. 绑定事件并编码完成后改名为 ``<clips_dir>/<camera_id>/<incident_id>.mp4``，
     回填 ``Incident.clip_path``（相对 clips_dir）与 ``clip_meta``；
  6. 保留策略：超过 ``clips_retention_days`` 或总量超过 ``clips_max_bytes`` 时
     按最旧优先清理，并清空对应事件的 clip_path。

回退：``clips_enabled=False`` 或找不到 ffmpeg 时不录制，纯透传（旧行为）；任何录制异常
都只记日志，绝不影响识别/告警主链路。

拆分后的模块（保持旧导入路径 `camwatch.recording.*` 不变）：
  - encoder.py  FfmpegClipEncoder / EncoderFactory
  - handle.py   RecordingHandle / resolve_clip_path
  - manager.py  RecordingManager
"""

from __future__ import annotations

from .encoder import EncoderFactory, FfmpegClipEncoder
from .handle import RecordingHandle, resolve_clip_path
from .manager import RecordingManager, logger

__all__ = [
    "EncoderFactory",
    "FfmpegClipEncoder",
    "RecordingHandle",
    "RecordingManager",
    "resolve_clip_path",
    "logger",
]
