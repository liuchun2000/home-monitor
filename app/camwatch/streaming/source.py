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
   - CAP_PROP_BUFFERSIZE=1。单连接模式由 SharedFrameSource 持续顺序读取，主线程只取最新帧；
     探测/兼容路径仍可用 latest=True 丢弃积压旧帧。

长跑稳定性（解码劣化）：
  RTSP 拉流跑几分钟后解码器会累积错误（日志 `error while decoding MB` /
  `corrupted macroblock` / `Invalid level prefix`）。这类劣化**不抛异常**：
  要么返回一张灰块/彩块图，要么彻底卡住反复吐同一帧。只靠 grab 抛异常判断失联，
  连接会被一直沿用，画质越跑越差直到取不到帧。所以这里按四类信号做健康判定，
  命中即释放连接重建：
    1) grab/read 抛异常或返回空帧（原有）；
    2) 连续读到"整幅均匀灰块"——FFmpeg 解码失败的典型填充帧（非黑场）；
    3) 连续收到完全相同的帧超过 frozen_timeout_s——流卡死、解码器不再前进；
    4) 连接寿命超过 max_age_s——主动重建，避免错误无限累积。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

from ..contracts import StreamHealthConfig

logger = logging.getLogger(__name__)

try:
    import cv2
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
        flush_frames: int = 8,
        max_age_s: float = 0.0,
        max_consecutive_failures: int = 3,
        failure_burst: int = 5,
        failure_window_s: float = 60.0,
        frozen_timeout_s: float = 90.0,
    ) -> None:
        self.source = source
        self.buffer_size = buffer_size
        self.drain_frames = drain_frames
        self.reconnect_interval_s = reconnect_interval_s
        self.target_width = target_width
        self.open_timeout_s = open_timeout_s
        # 重建连接后的第一次取帧多丢几帧：socket 里可能积压着重建前的老数据，
        # 不丢掉会拿到"上一段连接"的画面（与 404 空档期的残帧混在一起）。
        self.flush_frames = max(0, int(flush_frames))
        # 连接最长寿命：到期主动重建，把累积的解码错误清零。0 = 不主动重建。
        self.max_age_s = max(0.0, float(max_age_s))
        # 失败判定：连续 N 次，或 failure_window_s 内累计 M 次，判定这条连接已不可用。
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.failure_burst = max(1, int(failure_burst))
        self.failure_window_s = max(1.0, float(failure_window_s))
        # 完全相同的帧持续多久判定为卡死。0 = 不检测。
        self.frozen_timeout_s = max(0.0, float(frozen_timeout_s))

        self._cap: Any = None
        self._last_attempt = 0.0
        self._last_error = ""
        self._opened = False
        self._opened_at = 0.0
        self._reads_since_open = 0
        # 健康状态：供 /api/status 与日志观察，不参与业务判断
        self._failures: list[float] = []
        self._consec_failures = 0
        self._reconnects = 0
        self._reconnect_reason = ""
        self._last_signature: Any = None
        self._frozen_since = 0.0
        self._garbage_streak = 0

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
        self._opened_at = time.monotonic()
        self._reads_since_open = 0
        self._last_signature = None
        self._frozen_since = 0.0
        self._garbage_streak = 0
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
        self._opened_at = 0.0
        self._reads_since_open = 0

    def configure_health(self, config: StreamHealthConfig) -> None:
        """接收宿主健康参数（可选能力 ``ConfigurableStreamSource`` 的公开方法）。"""
        self.max_age_s = max(0.0, float(config.max_age_s))
        self.max_consecutive_failures = max(1, int(config.max_consecutive_failures))
        self.failure_burst = max(1, int(config.failure_burst))
        self.failure_window_s = max(1.0, float(config.failure_window_s))
        self.frozen_timeout_s = max(0.0, float(config.frozen_timeout_s))

    @property
    def is_opened(self) -> bool:
        return self._opened and self._cap is not None

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def opened_age_s(self) -> float:
        """当前这条连接已经用了多久（秒）；未连接返回 0。"""
        return max(0.0, time.monotonic() - self._opened_at) if self._opened_at else 0.0

    @property
    def health(self) -> dict[str, Any]:
        """连接健康快照，写进 /api/status 便于观察"到底重连过没有、为什么"。"""
        return {
            "opened": self.is_opened,
            "opened_age_s": round(self.opened_age_s, 1),
            "reconnects": self._reconnects,
            "reconnect_reason": self._reconnect_reason,
            "consecutive_failures": self._consec_failures,
            "last_error": self._last_error,
        }

    def _reconnect(self, reason: str) -> None:
        """释放连接并让下一次 read 立即重连（不等 reconnect_interval_s）。"""
        self._reconnects += 1
        self._reconnect_reason = reason
        self.close()
        self._last_attempt = 0.0
        self._consec_failures = 0
        self._failures.clear()
        logger.warning(
            "视频流重建连接: %s | 原因: %s | 累计重连 %d 次",
            self.source, reason, self._reconnects,
        )

    def _fail(self, reason: str, *, decisive: bool = False) -> None:
        """记录一次取帧失败。

        decisive=True 表示"这条连接已经确定坏了"（灰块、卡帧），直接重建，
        不走失败次数预算——那种情况再怎么重试也恢复不了，等阈值只是拖延。
        """
        now = time.monotonic()
        self._last_error = reason
        self._failures.append(now)
        self._consec_failures += 1
        self._last_signature = None
        self._frozen_since = 0.0
        self._garbage_streak = 0
        # 只保留窗口内的失败记录，避免长跑时列表无限增长
        self._failures = [t for t in self._failures if now - t <= self.failure_window_s]
        burst = len(self._failures)
        too_many = decisive or (
            self._consec_failures >= self.max_consecutive_failures or burst >= self.failure_burst
        )
        if too_many:
            suffix = "" if decisive else (
                f"（连续 {self._consec_failures} 次，{self.failure_window_s:.0f}s 内 {burst} 次）"
            )
            self._reconnect(f"{reason}{suffix}")
        else:
            self.close()

    def ensure_fresh(self, max_age_s: float | None = None) -> str:
        """连接寿命到期就主动重建，返回重建原因（未重建返回空串）。

        调用方应只在"重建不会打断业务"时调它——例如巡检期，而不是正在累积
        VLM 时序窗口的触发期。
        """
        limit = self.max_age_s if max_age_s is None else max(0.0, float(max_age_s))
        if limit <= 0 or not self.is_opened:
            return ""
        age = self.opened_age_s
        if age < limit:
            return ""
        reason = f"连接寿命 {age:.1f}s ≥ {limit:.1f}s，主动重建以清除累积解码错误"
        self._reconnect(reason)
        self.open()   # 立刻重连，避免调用方下一次取帧白等一个 reconnect_interval
        return reason

    def _signature(self, frame: Any) -> Any:
        """低成本的帧指纹：1/16 降采样后取哈希，用于判断"是不是同一张画面"。"""
        try:
            small = frame[::16, ::16]
            return hashlib.blake2b(small.tobytes(), digest_size=8).digest()
        except Exception:  # noqa: BLE001
            return None

    def _looks_like_garbage(self, frame: Any) -> bool:
        """判断是否为"整幅均匀中灰"的解码失败填充帧。

        只认中灰（Y≈128），不认黑场——正常视频里的全黑画面 mean 接近 0，不会误判。
        """
        if cv2 is None:
            return False
        try:
            small = frame[::8, ::8]
            mean = float(small.mean())
            std = float(small.std())
        except Exception:  # noqa: BLE001
            return False
        return std < 4.0 and 110.0 <= mean <= 148.0

    # ---------------------------------------------------------------- read
    def read(self, *, latest: bool = True) -> Any | None:
        """取一帧。latest=True 时先丢弃缓冲里的旧帧，尽量取当前帧。

        返回 None 表示这一刻取不到帧（调用方应稍后重试；连续失败会触发重连）。
        取到的帧如果是"解码失败灰块"或"卡死的重复帧"，同样返回 None 并按失败累计，
        不把坏帧交给 YOLO/VLM 污染判定。
        """
        now = time.monotonic()
        if not self.is_opened and now - self._last_attempt >= self.reconnect_interval_s:
            self._last_attempt = now
            self.open()
        if not self.is_opened:
            return None

        drain = self.drain_frames
        if self._reads_since_open == 0 and self.flush_frames > drain:
            drain = self.flush_frames   # 重建后的首读：把老连接积压的残帧丢干净

        try:
            if latest and drain > 0:
                for _ in range(drain):
                    if not self._cap.grab():
                        raise RuntimeError("grab 失败，流可能已断开")
                ok, frame = self._cap.retrieve()
            else:
                ok, frame = self._cap.read()
            if not ok or frame is None:
                raise RuntimeError("read 返回空帧")
        except Exception as exc:  # noqa: BLE001
            self._fail(str(exc))
            return None

        # 信号 2：解码失败留下的整幅灰块。单帧先放过（可能只是丢一个 GOP），
        # 连续两帧都是灰块就认定解码器已经救不回来，重建连接。
        if self._looks_like_garbage(frame):
            self._garbage_streak += 1
            if self._garbage_streak >= 2:
                self._fail(f"连续 {self._garbage_streak} 帧为解码失败灰块", decisive=True)
            else:
                self._last_error = "收到疑似解码失败帧（灰块），继续观察"
            return None

        # 信号 3：画面完全不动。真实摄像头有噪点，文件在播放，几乎不可能帧帧比特相同；
        # 出现说明解码器卡在最后一帧上不再前进，重连才恢复。
        if self.frozen_timeout_s > 0:
            sig = self._signature(frame)
            if sig is not None and sig == self._last_signature:
                if self._frozen_since == 0.0:
                    self._frozen_since = now
                elif now - self._frozen_since >= self.frozen_timeout_s:
                    self._fail(
                        f"画面连续 {now - self._frozen_since:.1f}s 完全未变化（流疑似卡死）",
                        decisive=True,
                    )
                    return None
            else:
                self._last_signature = sig
                self._frozen_since = 0.0

        self._consec_failures = 0
        self._garbage_streak = 0
        self._reads_since_open += 1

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