"""事件触发录像编码器：ffmpeg rawvideo(BGR) → libx264 mp4 流式管道。"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any, Callable

# logger 名固定为 camwatch.recording，按名称挂 handler 的调用方依赖它。
logger = logging.getLogger("camwatch.recording")


# --------------------------------------------------------------------------- 编码器
class FfmpegClipEncoder:
    """rawvideo(BGR) → libx264 mp4 的流式编码器。"""

    def __init__(
        self,
        path: Path,
        width: int,
        height: int,
        fps: int,
        *,
        ffmpeg_bin: str = "ffmpeg",
        crf: int = 28,
        preset: str = "ultrafast",
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            ffmpeg_bin,
            "-y",
            "-loglevel", "error",
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{width}x{height}",
            "-r", str(max(1, int(fps))),
            "-i", "pipe:0",
            "-an",
            "-c:v", "libx264",
            "-preset", preset,
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(self.path),
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._closed = False

    def write(self, frame: Any) -> None:
        if self._closed or self._proc.stdin is None:
            return
        data = frame
        try:
            import numpy as np

            data = np.ascontiguousarray(frame)
        except Exception:  # noqa: BLE001 - 缺 numpy 时直接尝试写 bytes
            pass
        raw = data.tobytes() if hasattr(data, "tobytes") else bytes(data)
        self._proc.stdin.write(raw)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            try:
                self._proc.kill()
            except Exception:
                pass
        err = b""
        try:
            if self._proc.stderr is not None:
                err = self._proc.stderr.read() or b""
        except Exception:  # noqa: BLE001
            pass
        if err:
            logger.warning("ffmpeg 录像编码告警 (%s): %s", self.path.name, err.decode("utf-8", "replace")[:300])


EncoderFactory = Callable[[Path, int, int, int], Any]
