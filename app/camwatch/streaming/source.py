"""基于 OpenCV 的视频流接入。

为什么用 OpenCV 而不是 ffmpeg 子进程：
  采样时机完全由代码控制 —— 巡检期低频取帧，命中 YOLO 关联物后立刻切换高频取帧，
  周期、窗口长度都能按事件规则动态改。ffmpeg -vf fps 那种固定节奏做不到这点。

来源归一化：
  - 推流入：摄像头/编码器把流推到 mediamtx（如 rtsp://host:8554/cam1），应用拉这个地址。
  - 拉流：外部 NVR / mediamtx / 其他服务的 rtsp/http 地址，直接填 pull_url。
  - file / device：本地 mp4 或 /dev/videoN，方便调试。
  三类统一为一个 pull_url，VideoStream 只认 URL。

低延迟要点：
  - RTSP 强制 TCP + nobuffer，避免 UDP 丢包与 FFmpeg 内部缓冲导致"取到几秒前的帧"。
  - CAP_PROP_BUFFERSIZE=1；取帧前 grab() 若干次丢掉积压旧帧，确保拿到当前帧。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

try:
    import cv2  # type: ignore
except ImportError:  # pragma: no cover - 允许无 opencv 环境下导入本包做自测
    cv2 = None  # type: ignore[assignment]

# 在 OpenCV 打开流之前设置；FFmpeg 后端在 open 时读取该环境变量。
os.environ.setdefault(
    "OPENCV_FFMPEG_CAPTURE_OPTIONS",
    "rtsp_transport;tcp|fflags;nobuffer|analyzeduration;1000000|probesize;2000000",
)


@dataclass
class StreamProbe:
    ok: bool
    message: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    backend: str = ""
    elapsed_s: float = 0.0


def resolve_url(pull_url: str, source_type: str, media_rtsp_base: str, ingest_path: str = "") -> str:
    """把摄像头配置解析成 OpenCV 可直接打开的地址。

    - mediamtx：若填了 ingest_path 而没填完整 pull_url，自动拼出 mediamtx 拉流地址。
    - device：纯数字视为摄像头索引。
    - direct/file：原样返回。
    """
    url = (pull_url or "").strip()
    if source_type == "mediamtx" and not url and ingest_path:
        return f"{media_rtsp_base.rstrip('/')}/{ingest_path.lstrip('/')}"
    if source_type == "device" and url.isdigit():
        return int(url)  # type: ignore[return-value]
    return url


class VideoStream:
    """可断线重连、可取当前最新帧的 OpenCV 流封装。"""

    def __init__(
        self,
        source: str | int,
        *,
        buffer_size: int = 1,
        drain_frames: int = 3,
        reconnect_interval_s: float = 2.0,
        target_width: int | None = None,
        open_timeout_s: float = 8.0,
    ) -> None:
        self.source = source
        self.buffer_size = buffer_size
        self.drain_frames = drain_frames
        self.reconnect_interval_s = reconnect_interval_s
        self.target_width = target_width
        self.open_timeout_s = open_timeout_s
        self._cap: Any = None
        self._last_attempt = 0.0
        self._last_error = ""
        self._opened = False

    # ---------------------------------------------------------------- lifecycle
    def _open_blocking(self, out: dict[str, Any]) -> None:
        """在独立线程里做真正可能挂起的 cv2.VideoCapture 调用。"""
        try:
            cap = cv2.VideoCapture(self.source)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, self.buffer_size)
            if not cap.isOpened():
                cap.release()
                out["error"] = f"无法打开流: {self.source}"
                return
            out["cap"] = cap
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"open 异常: {exc}"

    def open(self) -> bool:
        """D9：open 有硬超时。OpenCV 打开不可达 RTSP 时可能长时间挂起。

        用 daemon 线程执行 + join(timeout)，超时即判失败；线程结束后 cap 由 GC 释放，
        不会阻塞 worker 主循环，也不会阻止进程退出。
        """
        if cv2 is None:
            self._last_error = "未安装 opencv-python，无法拉流"
            return False
        self.close()
        out: dict[str, Any] = {}
        th = threading.Thread(
            target=self._open_blocking, args=(out,),
            name="camwatch-stream-open", daemon=True,
        )
        th.start()
        th.join(max(0.1, self.open_timeout_s))
        if th.is_alive():
            self._last_error = f"打开流超时（>{self.open_timeout_s:.0f}s）: {self.source}"
            self._opened = False
            return False
        if "cap" not in out:
            self._last_error = str(out.get("error", "打开流失败"))
            self._opened = False
            return False
        self._cap = out["cap"]
        self._opened = True
        self._last_error = ""
        return True

    def close(self) -> None:
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:  # noqa: BLE001
                pass
        self._cap = None
        self._opened = False

    @property
    def is_opened(self) -> bool:
        return self._opened and self._cap is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    # ---------------------------------------------------------------- read
    def read(self, *, latest: bool = True) -> Any | None:
        """取一帧。latest=True 时先丢弃缓冲里的旧帧，尽量取当前帧。

        返回 None 表示这一刻取不到帧（调用方应稍后重试；连续失败会触发重连）。
        """
        now = time.monotonic()
        if not self.is_opened and now - self._last_attempt >= self.reconnect_interval_s:
            self._last_attempt = now
            self.open()
        if not self.is_opened:
            return None

        try:
            if latest and self.drain_frames > 0:
                for _ in range(self.drain_frames):
                    if not self._cap.grab():
                        raise RuntimeError("grab 失败，流可能已断开")
                ok, frame = self._cap.retrieve()
            else:
                ok, frame = self._cap.read()
            if not ok or frame is None:
                raise RuntimeError("read 返回空帧")
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            self.close()
            return None

        if self.target_width and getattr(frame, "shape", None):
            h, w = frame.shape[:2]
            if w > self.target_width:
                scale = self.target_width / float(w)
                frame = cv2.resize(frame, (self.target_width, int(h * scale)), interpolation=cv2.INTER_AREA)
        return frame

    # ---------------------------------------------------------------- probe
    @classmethod
    def probe(cls, source: str | int, *, timeout_s: float = 8.0) -> StreamProbe:
        """摄像头管理页的"测试流"用：打开、取一帧、读元信息后关闭。

        D9：timeout_s 真正生效——探测整体放进 daemon 线程，超时即返回明确失败，
        而不是让 HTTP 请求跟着 OpenCV 一起挂起。
        """
        started = time.monotonic()
        if cv2 is None:
            return StreamProbe(False, "未安装 opencv-python", elapsed_s=time.monotonic() - started)
        result: dict[str, StreamProbe] = {}

        def work() -> None:
            stream = cls(source, open_timeout_s=timeout_s)
            try:
                if not stream.open():
                    result["probe"] = StreamProbe(False, stream.last_error)
                    return
                cap = stream._cap
                width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                # 用不带 drain 的 read，避免测试时跳过太多帧
                ok, _ = cap.read()
                if not ok:
                    result["probe"] = StreamProbe(
                        False, "打开成功但读不到帧（检查流是否有数据）", width, height, fps, "ffmpeg"
                    )
                else:
                    result["probe"] = StreamProbe(True, "连接正常", width, height, fps, "ffmpeg")
            except Exception as exc:  # noqa: BLE001
                result["probe"] = StreamProbe(False, f"探测异常: {exc}")
            finally:
                stream.close()

        th = threading.Thread(target=work, name="camwatch-stream-probe", daemon=True)
        th.start()
        th.join(max(0.1, timeout_s))
        probe = result.get("probe")
        if probe is None:
            return StreamProbe(
                False, f"探测超时（>{timeout_s:.0f}s），流可能不可达",
                elapsed_s=time.monotonic() - started,
            )
        probe.elapsed_s = time.monotonic() - started
        return probe