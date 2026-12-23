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
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .timeutil import epoch_to_local_iso

logger = logging.getLogger(__name__)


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


# --------------------------------------------------------------------------- 句柄
@dataclass
class RecordingHandle:
    rec_id: str
    camera_id: str
    rule_id: str
    trigger_ts: float
    tmp_path: Path
    clip_path: str = ""
    incident_id: str = ""
    bind_ts: float = 0.0
    finished: bool = False
    finalized: bool = False
    cancelled: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


def resolve_clip_path(clips_dir: str | os.PathLike[str], clip_path: str) -> Path | None:
    """把 DB 里的相对 clip_path 解析到 clips_dir 内；非法/越界返回 None。"""
    if not clip_path:
        return None
    try:
        base = Path(clips_dir).resolve()
        target = (base / clip_path).resolve()
        target.relative_to(base)
        return target
    except Exception:  # noqa: BLE001 - 路径异常按不存在处理
        return None


class RecordingManager:
    """事件触发录像管理器：录制、绑定事件、回填 DB、配额清理。"""

    def __init__(
        self,
        settings: Settings,
        db: Any = None,
        *,
        encoder_factory: EncoderFactory | None = None,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clips_dir = Path(settings.clips_dir)
        # 只有使用默认 ffmpeg 编码器时才需要系统 ffmpeg；注入自定义 encoder_factory
        # 或通过 CAMWATCH_CLIP_ENCODER_IMPL 装了第三方编码器时不检查 ffmpeg。
        if encoder_factory is not None:
            self._encoder_factory: EncoderFactory = encoder_factory
            self._uses_default_encoder = False
        else:
            plugin_factory = self._resolve_plugin_encoder(settings)
            if plugin_factory is not None:
                self._encoder_factory = plugin_factory
                self._uses_default_encoder = False
            else:
                self._encoder_factory = self._default_encoder_factory
                self._uses_default_encoder = True
        self._now_fn = now_fn
        self._mono_fn = mono_fn
        self._lock = threading.RLock()
        self._handles: dict[str, RecordingHandle] = {}
        self._active_by_camera: dict[str, str] = {}
        self._active_tmp_paths: set[str] = set()
        self._cleanup_stop = threading.Event()
        self._cleanup_thread: threading.Thread | None = None
        self._ffmpeg_checked = False
        self._ffmpeg_ok = False
        self._stats: dict[str, Any] = {
            "started": 0, "skipped_busy": 0, "finished": 0, "bound": 0,
            "failed": 0, "cleaned": 0, "freed_bytes": 0,
        }
        self._last_cleanup: dict[str, Any] = {}
        try:
            self.clips_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # ---------------------------------------------------------------- encoder
    def _ffmpeg_available(self) -> bool:
        if self._ffmpeg_checked:
            return self._ffmpeg_ok
        self._ffmpeg_checked = True
        binary = str(self.settings.ffmpeg_bin or "ffmpeg")
        if Path(binary).is_file():
            self._ffmpeg_ok = True
        else:
            self._ffmpeg_ok = shutil.which(binary) is not None
        if not self._ffmpeg_ok:
            logger.warning("事件录像已禁用：找不到 ffmpeg（CAMWATCH_FFMPEG=%s）", binary)
        return self._ffmpeg_ok

    def _default_encoder_factory(self, path: Path, width: int, height: int, fps: int) -> Any:
        return FfmpegClipEncoder(
            path, width, height, fps,
            ffmpeg_bin=str(self.settings.ffmpeg_bin or "ffmpeg"),
        )

    def _resolve_plugin_encoder(self, settings: Any) -> EncoderFactory | None:
        """解析 CAMWATCH_CLIP_ENCODER_IMPL；空或内置 ffmpeg 返回 None（走默认编码器）。

        工厂签名 ``(settings, path, width, height, fps)``；契约不兼容或解析失败只告警并
        退回内置 ffmpeg，避免一个坏插件让录像整条链路不可用。
        """
        impl = (getattr(settings, "clip_encoder_impl", "") or "").strip().lower()
        if not impl or impl == "ffmpeg":
            return None
        from . import registry

        def factory(path: Path, width: int, height: int, fps: int) -> Any:
            comp, _ = registry.build_component(
                "clip_encoder", impl, settings, path, width, height, fps, default="ffmpeg"
            )
            return comp

        try:
            # 预检一次（不构造实例）：确认实现存在且契约兼容，失败尽早告警
            probe = registry.resolve("clip_encoder", impl, default="ffmpeg")
            ok, reason = registry.check_contract(registry.contract_of(probe))
            if not ok:
                raise registry.PluginContractError(
                    f"clip_encoder 实现 {impl!r} 契约不兼容: {reason}"
                )
        except Exception as exc:  # noqa: BLE001 - 退回默认编码器
            logger.warning("clip_encoder 实现 %r 不可用，退回内置 ffmpeg: %s", impl, exc)
            return None
        return factory

    # ---------------------------------------------------------------- normalize frames
    @staticmethod
    def _resize(frame: Any, width: int, height: int) -> Any:
        try:
            shape = frame.shape
            if shape[1] == width and shape[0] == height:
                return frame
        except Exception:  # noqa: BLE001
            return frame
        try:
            import cv2

            return cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        except Exception:  # noqa: BLE001
            try:
                step_y = max(1, frame.shape[0] // height)
                step_x = max(1, frame.shape[1] // width)
                return frame[::step_y, ::step_x][:height, :width]
            except Exception:  # noqa: BLE001
                return frame

    # ---------------------------------------------------------------- start
    def start(
        self,
        camera_id: str,
        rule_id: str,
        pre_frames: list[Any],
        latest_frame: Callable[[], Any] | None,
        *,
        trigger_ts: float | None = None,
    ) -> RecordingHandle | None:
        """门控通过时调用：立即开始录制（触发前帧 + 触发后实时帧）。"""
        if not bool(self.settings.clips_enabled):
            return None
        if self._uses_default_encoder and not self._ffmpeg_available():
            return None
        now = self._mono_fn()
        with self._lock:
            active_id = self._active_by_camera.get(camera_id)
            if active_id:
                old = self._handles.get(active_id)
                if old is not None and not old.finished:
                    self._stats["skipped_busy"] += 1
                    return None
                self._active_by_camera.pop(camera_id, None)
            rec_id = uuid.uuid4().hex[:12]
            folder = self.clips_dir / camera_id
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("录像目录创建失败 %s: %s", folder, exc)
                return None
            tmp_path = folder / f"capture_{rec_id}.mp4"
            handle = RecordingHandle(
                rec_id=rec_id,
                camera_id=camera_id,
                rule_id=rule_id,
                trigger_ts=float(trigger_ts if trigger_ts is not None else now),
                tmp_path=tmp_path,
            )
            self._handles[rec_id] = handle
            self._active_by_camera[camera_id] = rec_id
            self._active_tmp_paths.add(str(tmp_path))
            self._stats["started"] += 1
        thread = threading.Thread(
            target=self._run,
            args=(handle, list(pre_frames or []), latest_frame),
            name=f"clip-{camera_id}-{rec_id}",
            daemon=True,
        )
        handle.thread = thread
        thread.start()
        return handle

    # ---------------------------------------------------------------- recording loop
    def _run(
        self,
        handle: RecordingHandle,
        pre_frames: list[Any],
        latest_frame: Callable[[], Any] | None,
    ) -> None:
        s = self.settings
        fps = max(1, int(getattr(s, "clip_fps", 10) or 10))
        pre_s = max(0.0, float(getattr(s, "clip_pre_s", 5.0) or 0.0))
        post_s = max(0.0, float(getattr(s, "clip_post_s", 15.0) or 0.0))
        tail_s = max(0.0, float(getattr(s, "clip_tail_s", 2.0) or 0.0))
        max_s = max(1.0, float(getattr(s, "clip_max_s", 30.0) or 30.0))
        trigger_ts = float(handle.trigger_ts)
        started_mono = self._mono_fn()
        encoder: Any = None
        frames_written = 0
        try:
            # 触发前帧：优先主环全尺寸帧，缺省才用预取小图；按时间排序。
            main_pre = [it for it in pre_frames if getattr(it, "source", "main") != "prefetch"]
            pre_items = sorted(
                (main_pre or pre_frames), key=lambda it: float(getattr(it, "ts", 0.0) or 0.0)
            )
            first = None
            for it in reversed(pre_items):
                frame = getattr(it, "frame", None)
                if frame is not None:
                    first = frame
                    break
            if first is None and latest_frame is not None:
                deadline = self._mono_fn() + 1.5
                while first is None and self._mono_fn() < deadline and not handle.stop_event.is_set():
                    frame = latest_frame()
                    if frame is not None:
                        first = frame
                        break
                    time.sleep(0.03)
            if first is None:
                handle.error = "no frame available"
                return

            try:
                h0, w0 = first.shape[:2]
            except Exception as exc:  # noqa: BLE001
                handle.error = f"bad frame shape: {exc}"
                return
            target_w = max(64, min(int(getattr(s, "clip_width", 640) or 640), int(w0)))
            target_h = max(36, int(round(h0 * target_w / float(w0))))
            encoder = self._encoder_factory(handle.tmp_path, target_w, target_h, fps)
            last_frame = self._resize(first, target_w, target_h)

            def write(frame: Any) -> None:
                nonlocal frames_written, last_frame
                if frame is None:
                    frame = last_frame
                resized = self._resize(frame, target_w, target_h)
                encoder.write(resized)
                frames_written += 1
                last_frame = resized

            # 触发前：把 pre_s 秒均摊为 pre_s*fps 帧，按时间戳取「当时最新一帧」。
            pre_ticks = int(round(pre_s * fps))
            timeline_start = trigger_ts - pre_s
            for i in range(1, pre_ticks + 1):
                if handle.stop_event.is_set():
                    break
                t = timeline_start + i / float(fps)
                chosen = None
                for it in pre_items:
                    if float(getattr(it, "ts", 0.0) or 0.0) <= t:
                        chosen = getattr(it, "frame", None)
                    else:
                        break
                write(chosen if chosen is not None else last_frame)

            # 触发后：按 fps 取共享帧源最新帧，直到达到 post_s / 绑定后 tail_s / max_s。
            next_ts = float(trigger_ts)
            while True:
                now = self._mono_fn()
                if handle.stop_event.is_set():
                    break
                if now >= trigger_ts + max_s:
                    break
                bound = bool(handle.incident_id) and handle.bind_ts > 0
                if now >= trigger_ts + post_s:
                    if bound and now >= handle.bind_ts + tail_s:
                        break
                    if not bound and now >= trigger_ts + max_s:
                        break
                frame = None
                if latest_frame is not None:
                    try:
                        frame = latest_frame()
                    except Exception:  # noqa: BLE001 - 帧源异常按重复上一帧处理
                        frame = None
                if frame is not None:
                    last_frame = self._resize(frame, target_w, target_h)
                    encoder.write(last_frame)
                    frames_written += 1
                else:
                    encoder.write(last_frame)
                    frames_written += 1
                next_ts += 1.0 / float(fps)
                sleep = next_ts - self._mono_fn()
                if sleep > 0:
                    handle.stop_event.wait(min(sleep, 0.5))
        except Exception as exc:  # noqa: BLE001 - 录制失败不能影响主链路
            handle.error = str(exc)
            logger.warning("事件录像失败 camera=%s rule=%s: %s", handle.camera_id, handle.rule_id, exc)
        finally:
            if encoder is not None:
                try:
                    encoder.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("录像编码器关闭失败: %s", exc)
            try:
                size = handle.tmp_path.stat().st_size if handle.tmp_path.exists() else 0
            except OSError:
                size = 0
            ended = self._now_fn()
            handle.meta = {
                "pre_s": pre_s,
                "post_s": post_s,
                "tail_s": tail_s,
                "max_s": max_s,
                "fps": fps,
                "frames": frames_written,
                "duration_s": round(frames_written / float(fps), 2),
                "width": target_w if "target_w" in locals() else 0,
                "height": target_h if "target_h" in locals() else 0,
                "codec": "h264",
                "format": "mp4",
                "source": "main_ring_640px",
                "size_bytes": size,
                "pre_frames": len(pre_frames),
                "trigger_ts": round(trigger_ts, 3),
                "recorded_at": epoch_to_local_iso(ended),
                "record_elapsed_s": round(self._mono_fn() - started_mono, 2),
            }
            if handle.error:
                handle.meta["error"] = handle.error
            with self._lock:
                handle.finished = True
                self._stats["finished"] += 1
                if handle.error:
                    self._stats["failed"] += 1
                self._active_tmp_paths.discard(str(handle.tmp_path))
                if self._active_by_camera.get(handle.camera_id) == handle.rec_id:
                    self._active_by_camera.pop(handle.camera_id, None)
            self._finalize_if_ready(handle)

    # ---------------------------------------------------------------- bind / finalize
    def bind(self, handle: RecordingHandle | None, incident_id: str) -> None:
        """事件落库后把录制句柄绑定到事件：编码完成后改名并回填 DB。"""
        if handle is None or not incident_id:
            return
        with self._lock:
            if handle.cancelled:
                return  # 已判定无事件并取消录制，不再回收
            if handle.incident_id and handle.incident_id != incident_id:
                return  # 已绑定过其他事件（重试场景），不覆盖
            handle.incident_id = incident_id
            handle.bind_ts = self._mono_fn()
        self._finalize_if_ready(handle)

    def _finalize_if_ready(self, handle: RecordingHandle) -> None:
        with self._lock:
            if handle.finalized or not handle.finished:
                return
            if not handle.incident_id:
                if handle.cancelled:
                    # 无事件取消的录制当即删除临时文件，不等 10 分钟孤儿清理。
                    handle.finalized = True
                    try:
                        handle.tmp_path.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("取消录像临时文件清理失败 %s: %s", handle.tmp_path, exc)
                        return
                    self._active_tmp_paths.discard(str(handle.tmp_path))
                    self._stats["cancelled"] = self._stats.get("cancelled", 0) + 1
                return
            if handle.error or not handle.tmp_path.exists():
                handle.finalized = True
                return
            dest = self.clips_dir / handle.camera_id / f"{handle.incident_id}.mp4"
            rel_path = f"{handle.camera_id}/{handle.incident_id}.mp4"
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    dest.unlink()
                os.replace(handle.tmp_path, dest)
            except OSError as exc:
                logger.warning("录像片段落盘失败 %s: %s", dest, exc)
                handle.finalized = True
                return
            handle.clip_path = rel_path
            handle.finalized = True
            self._stats["bound"] += 1
            meta = dict(handle.meta)
            meta["incident_id"] = handle.incident_id
            meta["clip_path"] = rel_path
            meta["bound"] = True
        updated = None
        if self.db is not None:
            try:
                updated = self.db.update_incident_clip(handle.incident_id, rel_path, meta)
            except Exception as exc:  # noqa: BLE001
                logger.warning("录像回填事件失败 %s: %s", handle.incident_id, exc)
                return
        if self.db is not None and updated is None:
            # 事件在录制期间被删：清掉刚生成的孤儿片段
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            handle.clip_path = ""

    def cancel_camera(self, camera_id: str) -> None:
        """摄像头停止时结束其进行中的录制（已绑定事件仍会正常收尾）。"""
        with self._lock:
            rec_id = self._active_by_camera.get(camera_id)
            handle = self._handles.get(rec_id) if rec_id else None
        if handle is not None:
            if not handle.incident_id:
                handle.cancelled = True
            handle.stop_event.set()
            self._finalize_if_ready(handle)

    def cancel(self, handle: RecordingHandle | None) -> None:
        if handle is None:
            return
        handle.cancelled = True
        handle.stop_event.set()
        self._finalize_if_ready(handle)

    # ---------------------------------------------------------------- stats / describe
    def stats(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._stats)
            out["active"] = sum(
                1 for rid in self._active_by_camera.values()
                if (h := self._handles.get(rid)) is not None and not h.finished
            )
            out["enabled"] = bool(self.settings.clips_enabled)
            return out

    def storage_status(self) -> dict[str, Any]:
        """片段目录用量与配额水位：供 /api/health、健康告警与运维查看。"""
        total = 0
        files = 0
        oldest: float | None = None
        try:
            for p in self.clips_dir.rglob("*.mp4"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                total += st.st_size
                files += 1
                if oldest is None or st.st_mtime < oldest:
                    oldest = st.st_mtime
        except OSError:
            pass
        limit = int(self.settings.clips_max_bytes or 0)
        ratio = (total / limit) if limit > 0 else 0.0
        return {
            "clips_dir": str(self.clips_dir),
            "clips_bytes": total,
            "clip_files": files,
            "limit_bytes": limit,
            "ratio": round(ratio, 4),
            "retention_days": float(self.settings.clips_retention_days or 0),
            "oldest_ts": epoch_to_local_iso(oldest) if oldest else "",
            "last_cleanup": dict(self._last_cleanup),
        }

    # ---------------------------------------------------------------- retention
    def cleanup(self, *, now: float | None = None) -> dict[str, Any]:
        """按保留天数 + 总量配额清理最旧片段，并清空对应事件的 clip_path。"""
        now_ts = float(now if now is not None else self._now_fn())
        days = float(self.settings.clips_retention_days or 0)
        max_bytes = int(self.settings.clips_max_bytes or 0)
        deleted = 0
        freed = 0
        entries: list[tuple[float, int, Path]] = []
        with self._lock:
            active_paths = set(self._active_tmp_paths)
        try:
            candidates = list(self.clips_dir.rglob("*.mp4"))
        except OSError:
            candidates = []

        def _delete(path: Path, reason: str) -> None:
            nonlocal deleted, freed
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                return
            deleted += 1
            freed += size
            # 只有按事件命名（<camera>/<incident_id>.mp4）的片段才回写事件；
            # 临时 capture_*.mp4 没有对应事件。
            if path.name.startswith("capture_"):
                return
            if self.db is not None:
                try:
                    self.db.clear_incident_clip(path.stem, cleaned_reason=reason)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("清理片段后回写事件失败 %s: %s", path, exc)

        for p in candidates:
            if str(p) in active_paths:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            # 未绑定事件的临时片段（如 schedule 巡检未命中、VLM 失败）10 分钟后当作孤儿清理，
            # 不等保留天数，避免长期占盘；仍处于活动录制的临时文件已在上面跳过。
            if p.name.startswith("capture_") and (now_ts - st.st_mtime) > 600:
                _delete(p, "orphan_tmp")
                continue
            if days > 0 and (now_ts - st.st_mtime) > days * 86400:
                _delete(p, "retention_days")
                continue
            entries.append((st.st_mtime, st.st_size, p))

        total = sum(sz for _, sz, _ in entries)
        if max_bytes > 0 and total > max_bytes:
            entries.sort(key=lambda x: x[0])  # 最旧优先
            for _, sz, p in entries:
                if total <= max_bytes:
                    break
                _delete(p, "max_bytes")
                total -= sz

        result = {
            "deleted": deleted,
            "freed_bytes": freed,
            "clips_bytes": total,
            "at": epoch_to_local_iso(now_ts),
        }
        with self._lock:
            self._last_cleanup = result
            self._stats["cleaned"] += deleted
            self._stats["freed_bytes"] += freed
        if deleted:
            logger.info(
                "片段保留清理: 删除 %d 个，释放 %.1f MB", deleted, freed / (1024 * 1024)
            )
        return result

    def start_background(self, interval_s: float = 3600.0) -> None:
        """启动周期性保留清理（启动时先跑一次，之后每小时一次）。"""
        if self._cleanup_thread is not None:
            return
        self.cleanup()
        self._cleanup_stop.clear()

        def loop() -> None:
            while not self._cleanup_stop.wait(max(60.0, interval_s)):
                try:
                    self.cleanup()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("片段保留清理异常: %s", exc)

        self._cleanup_thread = threading.Thread(
            target=loop, name="camwatch-clip-retention", daemon=True
        )
        self._cleanup_thread.start()

    def close(self, timeout: float = 2.0) -> None:
        self._cleanup_stop.set()
        with self._lock:
            handles = [
                h for rid in self._active_by_camera.values()
                if (h := self._handles.get(rid)) is not None and not h.finished
            ]
        for h in handles:
            h.stop_event.set()
        for h in handles:
            if h.thread is not None and h.thread.is_alive():
                h.thread.join(timeout=timeout)
        if self._cleanup_thread is not None and self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=1.0)
