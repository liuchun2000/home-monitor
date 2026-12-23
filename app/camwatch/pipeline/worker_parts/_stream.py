"""流健康 / 帧源重建 / 预取保活 / 采样节拍相关方法。"""

from __future__ import annotations

from typing import Any

from ...contracts import StreamHealthConfig
from ...models import PipelineState, TriggerMode
from .._worker_common import RuleRuntime, WorkerBase, logger


class StreamMixin(WorkerBase):
    """按职责从 CameraWorker 拆出的 mixin；共享 self 状态，无独立实例状态。"""

    def _stream_max_age_s(self) -> float:
        """连接寿命按摄像头独立配置。

        老摄像头/假对象若没有 stream_max_age_s 字段，回退到全局 settings（兼容旧行为）；
        真实 Camera 模型该字段默认 0（关闭周期重建），所以库里没有此字段的摄像头读到的是 0。
        """
        value = getattr(self.camera, "stream_max_age_s", None)
        if value is None:
            return float(self.settings.stream_max_age_s)
        return float(value)


    def _default_stream(self) -> Any:
        """构造流源：按摄像头覆盖 → 全局 CAMWATCH_STREAM_IMPL → 内置 video 依次回退。"""
        from ... import registry
        from ...overrides import camera_override

        candidates: list[str] = []
        override = camera_override(self.camera, "stream")
        if override:
            candidates.append(override)
        global_impl = (getattr(self.settings, "stream_impl", "") or "").strip().lower()
        if global_impl and global_impl not in candidates:
            candidates.append(global_impl)
        for impl in candidates:
            try:
                stream, _ = registry.build_component(
                    "stream", impl, self.settings, self.camera, default="video",
                    wrap_guard=True,
                )
                if impl == override:
                    logger.info("摄像头 %s 使用按路覆盖的 stream 实现 %r", self.camera.name, impl)
                return stream
            except Exception as exc:  # noqa: BLE001 - 插件不可用退回下一候选/内置流源
                logger.warning(
                    "摄像头 %s 的 stream 实现 %r 不可用，尝试下一候选: %s",
                    self.camera.name, impl, exc,
                )
        stream, _ = registry.build_component(
            "stream", "", self.settings, self.camera, default="video", wrap_guard=True
        )
        return stream


    def _stream_health_config(self) -> StreamHealthConfig:
        """当前路生效的健康参数快照（摄像头级寿命优先于全局）。"""
        return StreamHealthConfig(
            max_age_s=self._stream_max_age_s(),
            max_consecutive_failures=int(self.settings.stream_max_consecutive_failures),
            failure_burst=int(self.settings.stream_failure_burst),
            failure_window_s=float(self.settings.stream_failure_window_s),
            frozen_timeout_s=float(self.settings.stream_frozen_timeout_s),
        )

    def _tune_stream(self, stream: Any) -> None:
        """把健康参数交给流源可选的公开能力 ``configure_health(config)``。

        不再对任意流源 ``setattr`` 强灌内部字段（这层隐式依赖已收口到
        ``ConfigurableStreamSource`` 可选协议）；未实现该能力的第三方流源保持自身默认配置。
        """
        if stream is None:
            return
        configure = getattr(stream, "configure_health", None)
        if not callable(configure):
            return
        try:
            configure(self._stream_health_config())
        except Exception as exc:  # noqa: BLE001 - 调参失败不该阻断取帧
            logger.warning(
                "流源 %s 应用健康参数失败（保持其默认配置）: %s",
                getattr(stream, "name", type(stream).__name__), exc,
            )


    def _stream_health(self) -> dict[str, Any]:
        return self._frame_source.health()


    def _sync_stream_health(self) -> None:
        """把连接重建次数/原因/寿命同步到 /api/status，便于判断是否靠重连续命。"""
        health = self._stream_health()
        if not health:
            return
        with self._status_lock:
            self._status.stream_reconnects = int(health.get("reconnects", 0) or 0)
            self._status.stream_reconnect_reason = str(health.get("reconnect_reason", "") or "")
            self._status.stream_opened_age_s = float(health.get("opened_age_s", 0.0) or 0.0)
            self._status.rtsp_connections = int(health.get("rtsp_connections", 1) or 1)
            self._status.decoded_frames = int(health.get("decoded_frames", 0) or 0)
            self._status.dropped_frames = int(health.get("dropped_frames", 0) or 0)
            self._status.decoded_fps = float(health.get("decoded_fps", 0.0) or 0.0)
            self._status.last_frame_age_s = float(health.get("last_frame_age_s", 0.0) or 0.0)
            self._status.prefetch_frames = int(health.get("prefetch_frames", 0) or 0)
            # P1：延迟队列瞬时深度/高水位/容量同步到 /api/status
            self._status.delay_queue = {
                k: health.get(k, 0)
                for k in (
                    "delay_queue_len", "delay_queue_cap", "delay_queue_high_water",
                    "delay_queue_fill_pct", "delay_queue_dropped", "buffer_s",
                )
            }


    def _stream_is_safe_to_rebuild(self) -> bool:
        """触发期不能断流：时序窗口正靠这条连接连续取帧，断了窗口就残缺。

        P5：VLM 期不再拦截——窗口帧已锁定在内存里，此时重建流不会破坏证据，
        否则一次 100s 的慢 VLM 会让连接 100s 无法自愈。
        """
        return not any(
            rt.state == PipelineState.TRIGGERED for rt in self.runtimes.values()
        )


    def _keepalive_frame(self, now: float) -> None:
        """VLM 期间低频续帧：只入 ring，不跑 YOLO、不计 samples_total。"""
        interval = float(self.settings.vlm_keepalive_interval_s or 0.0)
        if interval <= 0 or now - self._last_keepalive_ts < interval:
            return
        snapshot = self._frame_source.latest()
        if snapshot is None:
            return
        self._last_keepalive_ts = now
        self.ring.add(snapshot.capture_ts, snapshot.frame, [])


    def _eval_interval(self, rt: RuleRuntime, now: float) -> float:
        """C1：IDLE 评估节拍。运动期/姿态累计期走高频，否则退回兜底巡检。

        - motion 模式 + 帧源有运动信号 → active_interval_s（把"发现"提速到亚秒级）；
        - 姿态门控已见倒地候选（pose_since>0）→ 强制维持高频，避免确认被切回 5s 而失败；
        - 其余（含静止倒地靠兜底巡检）→ idle_interval_s。
        """
        rule = rt.rule
        if rule.trigger_mode == TriggerMode.MOTION and self._frame_source.motion_active(now):
            return rule.active_interval_s
        if rt.pose_since > 0.0 and rule.use_pose:
            return rule.active_interval_s
        return rule.idle_interval_s


    def _next_due(self, now: float) -> float | None:
        """下一次取帧时刻 = 所有规则下一次动作时刻的最小值。

        D1：VLM 状态不参与取帧节拍（它只需要轮询 future，不需要新帧），
        全部规则都在 VLM 时返回 None，主循环转入纯轮询而不读帧。
        """
        dues: list[float] = []
        for rt in self.runtimes.values():
            rule = rt.rule
            if rt.state == PipelineState.IDLE:
                dues.append(rt.last_eval_ts + self._eval_interval(rt, now))
            elif rt.state == PipelineState.TRIGGERED:
                active_due = rt.last_active_ts + rule.active_interval_s
                dues.append(min(active_due, rt.resource_wait_until)
                            if rt.resource_wait_until > 0.0 else active_due)
            elif rt.state == PipelineState.COOLDOWN:
                dues.append(rt.cooldown_until)
            elif rt.state == PipelineState.VLM:
                continue
            else:
                dues.append(now + 0.25)
        return min(dues) if dues else None

