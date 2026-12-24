"""事件触发录像：片段编码、事件绑定与保留清理。

只录门控通过的片段而非 7×24 常录：触发瞬间即启动录制，先把触发前帧按时间均摊写入，
再按固定 fps 从共享帧源取最新帧续录，避免 VLM 排队延迟错过事发画面。每段录制在独立
守护线程中执行，任何失败只记日志，绝不影响识别/告警主链路。

生命周期：``start()`` 创建临时 ``capture_<id>.mp4`` → 事件落库后 ``bind(handle, incident_id)``
绑定 → 编码结束时把临时文件改名为 ``<camera_id>/<incident_id>.mp4`` 并回填数据库；
未绑定事件的录制由 ``cancel()`` 删除临时文件。每路摄像头同时最多一段进行中的录制
（由 ``_active_by_camera`` 保证）。``cleanup()`` 按保留天数与总量配额清理最旧片段，
并同步清空对应事件的 ``clip_path``。

编码器可替换：默认 ``FfmpegClipEncoder``（需系统 ffmpeg），另可注入 ``encoder_factory``、
经 ``CAMWATCH_CLIP_ENCODER_IMPL`` 配置全局插件，或用 ``Camera.component_overrides``
按路覆盖；优先级为按路覆盖 > 注入/全局插件 > 默认 ffmpeg，解析失败只告警并回退默认编码器。
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..timeutil import epoch_to_local_iso
from .encoder import EncoderFactory, FfmpegClipEncoder
from .handle import RecordingHandle

logger = logging.getLogger("camwatch.recording")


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
        self._injected_factory = encoder_factory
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

    def _camera_encoder_override(self, camera_id: str) -> str:
        """按摄像头读取 clip_encoder 覆盖实现名（无库/无配置返回空串）。"""
        if self.db is None:
            return ""
        try:
            cam = self.db.get_camera(camera_id)
        except Exception:  # noqa: BLE001 - 读取失败按未覆盖处理
            return ""
        if cam is None:
            return ""
        from ..overrides import camera_override

        return camera_override(cam, "clip_encoder")

    def _encoder_factory_for(self, camera_id: str) -> EncoderFactory:
        """选择该路摄像头的编码器工厂：按路覆盖 > 注入/全局插件 > 默认 ffmpeg。"""
        if self._injected_factory is not None:
            return self._injected_factory
        impl = self._camera_encoder_override(camera_id)
        if impl:
            from .. import registry

            try:
                registry.resolve_checked("clip_encoder", impl, default="ffmpeg")
            except Exception as exc:  # noqa: BLE001 - 覆盖不可用回退全局
                logger.warning(
                    "摄像头 %s 的 clip_encoder 覆盖实现 %r 不可用，回退全局编码器: %s",
                    camera_id, impl, exc,
                )
                return self._encoder_factory

            def factory(path: Path, width: int, height: int, fps: int) -> Any:
                comp, _ = registry.build_component(
                    "clip_encoder", impl, self.settings, path, width, height, fps,
                    default="ffmpeg", wrap_guard=True,
                )
                return comp

            return factory
        return self._encoder_factory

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
        from .. import registry

        def factory(path: Path, width: int, height: int, fps: int) -> Any:
            comp, _ = registry.build_component(
                "clip_encoder", impl, settings, path, width, height, fps, default="ffmpeg",
                wrap_guard=True,
            )
            return comp

        try:
            # 统一走 resolve_checked（与 bootstrap / preflight 同一契约解析入口）
            registry.resolve_checked("clip_encoder", impl, default="ffmpeg")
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
        # 仅默认 ffmpeg 编码器依赖系统 ffmpeg；按路覆盖或注入的编码器不受影响。
        override_impl = self._camera_encoder_override(camera_id)
        if self._uses_default_encoder and not override_impl and not self._ffmpeg_available():
            return None
        now = self._mono_fn()
        with self._lock:
            # 每路同时只保留一段活动录制，避免多次触发写同一目录互相抢文件；
            # 命中进行中的录制直接跳过，已结束未绑定的旧句柄由收尾逻辑清理。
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
            # 先写 capture_<id>.mp4 临时名，等事件 id 确定后再改名为 <incident_id>.mp4，
            # 避免启动录制时还没有事件主键。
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
    def _resolve_first_frame(
        self,
        handle: RecordingHandle,
        pre_frames: list[Any],
        latest_frame: Callable[[], Any] | None,
    ) -> tuple[list[Any], Any | None]:
        """选出触发前帧列表（按时间排序）与编码起始帧（无预取帧时等待最新帧）。"""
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
        return pre_items, first

    def _write_pre_frames(
        self,
        handle: RecordingHandle,
        pre_items: list[Any],
        write: Callable[[Any], None],
        pre_s: float,
        fps: int,
        trigger_ts: float,
    ) -> None:
        """把 pre_s 秒均摊为 pre_s*fps 帧，按时间戳取「当时最新一帧」写入编码器。"""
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
            write(chosen)

    def _write_post_frames(
        self,
        handle: RecordingHandle,
        capture: Callable[[Any], None],
        latest_frame: Callable[[], Any] | None,
        trigger_ts: float,
        post_s: float,
        tail_s: float,
        max_s: float,
        fps: int,
    ) -> None:
        """触发后按 fps 取共享帧源最新帧，直到达到 post_s / 绑定后 tail_s / max_s。"""
        next_ts = float(trigger_ts)
        while True:
            now = self._mono_fn()
            # 结束条件三路竞合：主动停止、max_s 硬顶、post_s 之后再看是否已绑定事件。
            # 绑定事件后额外保留 tail_s；一直未绑定则由 max_s 兜底，避免无主长录像。
            if handle.stop_event.is_set():
                break
            if now >= trigger_ts + max_s:
                break
            bound = bool(handle.incident_id) and handle.bind_ts > 0
            if now >= trigger_ts + post_s and bound and now >= handle.bind_ts + tail_s:
                break
            frame = None
            if latest_frame is not None:
                try:
                    frame = latest_frame()
                except Exception:  # noqa: BLE001 - 帧源异常按重复上一帧处理
                    # capture(None) 会沿用 last_frame 续写，单帧读取失败不中止整段录像。
                    frame = None
            capture(frame)
            next_ts += 1.0 / float(fps)
            sleep = next_ts - self._mono_fn()
            if sleep > 0:
                handle.stop_event.wait(min(sleep, 0.5))

    def _run(
        self,
        handle: RecordingHandle,
        pre_frames: list[Any],
        latest_frame: Callable[[], Any] | None,
    ) -> None:
        # 各时长参数：触发前 pre_s、触发后 post_s、事件绑定后再留 tail_s，
        # 全程不得超过 max_s；未绑定事件时由 max_s 兜底结束，避免无主长录像。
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
            # 起始帧决定编码分辨率：优先取触发前帧列表里最新的有效帧，
            # 无预取帧时最多等 1.5s 取共享帧源的最新帧。
            pre_items, first = self._resolve_first_frame(handle, pre_frames, latest_frame)
            if first is None:
                handle.error = "no frame available"
                return

            try:
                h0, w0 = first.shape[:2]
            except Exception as exc:  # noqa: BLE001
                handle.error = f"bad frame shape: {exc}"
                return
            # 宽度不超过原帧宽度，避免放大浪费编码开销；高度按首帧宽高比等比推算。
            target_w = max(64, min(int(getattr(s, "clip_width", 640) or 640), int(w0)))
            target_h = max(36, int(round(h0 * target_w / float(w0))))
            encoder = self._encoder_factory_for(handle.camera_id)(
                handle.tmp_path, target_w, target_h, fps
            )
            last_frame = self._resize(first, target_w, target_h)

            # 触发前按时间轴均摊：某时刻没有真实帧时复用上一帧，保证时长与帧率一致。
            def write(frame: Any) -> None:
                nonlocal frames_written, last_frame
                if frame is None:
                    frame = last_frame
                resized = self._resize(frame, target_w, target_h)
                encoder.write(resized)
                frames_written += 1
                last_frame = resized

            # 触发后按固定节拍取最新帧：缺帧时沿用 last_frame 续写，
            # 有帧时先刷新 last_frame 再写入，避免编码出现空档。
            def capture(frame: Any) -> None:
                nonlocal frames_written, last_frame
                if frame is not None:
                    last_frame = self._resize(frame, target_w, target_h)
                encoder.write(last_frame)
                frames_written += 1

            self._write_pre_frames(handle, pre_items, write, pre_s, fps, trigger_ts)
            self._write_post_frames(
                handle, capture, latest_frame, trigger_ts, post_s, tail_s, max_s, fps
            )
        except Exception as exc:  # noqa: BLE001 - 录制失败不能影响主链路
            handle.error = str(exc)
            logger.warning("事件录像失败 camera=%s rule=%s: %s", handle.camera_id, handle.rule_id, exc)
        finally:
            # 无论成功/失败/取消都要落 meta、释放该摄像头的活动录制占用，
            # 再由 _finalize_if_ready 决定绑定事件、改临时文件名还是清理孤儿文件。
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
