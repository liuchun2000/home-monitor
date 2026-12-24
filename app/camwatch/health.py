"""系统健康告警（接口）。

仅提供按需评估的 HTTP 接口，不启动后台推送或前端横幅/健康页；把
``/api/status``、``/api/health`` 与片段存储用量里已经存在的可观测字段，推导成
结构化告警并通过 ``GET /api/health/alerts`` 暴露，供外部监控/后续迭代消费。

检测项（均要求持续 ``health_sustain_s`` 秒才进入 alerts，避免启动/配置热更新抖动；
持续期内进入 pending 并带 held_s 便于观察）：
  - camera_offline:  摄像头 state in (error, connecting)，critical；
  - stream_frozen:   last_frame_age_s > stream_frozen_timeout_s，critical；
  - vlm_unavailable: /api/health 探测 vlm_reachable=false，warning → 持续 2×阈值后 critical；
  - disk_watermark:  片段目录用量 / clips_max_bytes ≥ 80% warning、≥ 95% critical。

状态机在内存中维护 since/last_seen；条件消失即记为 recovered（保留最近 50 条）。
这是无状态判断的按需评估：调用方按自身轮询频率访问接口即可推动持续时间累计。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .config import Settings
from .timeutil import epoch_to_local_iso


class HealthMonitor:
    """按需评估的健康告警器（线程安全；now_fn 可注入便于测试）。"""

    def __init__(self, settings: Settings, now_fn: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._tracks: dict[str, dict[str, Any]] = {}
        self._recoveries: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- conditions
    def _conditions(
        self,
        status_rows: list[Any],
        health: dict[str, Any] | None,
        storage: dict[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        settings = self.settings
        conds: dict[str, dict[str, Any]] = {}
        frozen_timeout = float(getattr(settings, "stream_frozen_timeout_s", 90.0) or 90.0)

        # 逐摄像头聚合两类条件：离线/重连中（error/connecting）与画面卡死（帧龄超阈值）。
        # 两者按独立键写入，同一路可能同时命中；未启动/已停用摄像头全部跳过，避免误报。
        for row in status_rows or []:
            if hasattr(row, "model_dump"):
                data = row.model_dump(mode="json")
            else:
                data = dict(row or {})
            camera_id = str(data.get("camera_id") or "")
            if not camera_id:
                continue
            state = str(data.get("state") or "")
            if state == "stopped":
                continue  # 未启动/已停用摄像头不报离线；画面卡死同理
            name = str(data.get("camera_name") or camera_id)

            if state in ("error", "connecting"):
                conds[f"camera_offline:{camera_id}"] = {
                    "kind": "camera_offline",
                    "severity": "critical",
                    "camera_id": camera_id,
                    "message": f"摄像头「{name}」离线/重连中（state={state}）",
                    "details": {
                        "state": state,
                        "last_error": data.get("last_error", ""),
                        "stream_reconnects": data.get("stream_reconnects", 0),
                        "stream_reconnect_reason": data.get("stream_reconnect_reason", ""),
                    },
                }

            age = float(data.get("last_frame_age_s") or 0.0)
            if age > frozen_timeout:
                conds[f"stream_frozen:{camera_id}"] = {
                    "kind": "stream_frozen",
                    "severity": "critical",
                    "camera_id": camera_id,
                    "message": (
                        f"摄像头「{name}」画面卡死：最近一帧已过去 {age:.0f}s"
                        f"（阈值 {frozen_timeout:.0f}s）"
                    ),
                    "details": {
                        "last_frame_age_s": age,
                        "decoded_fps": data.get("decoded_fps", 0.0),
                        "state": state,
                    },
                }

        if isinstance(health, dict) and health.get("vlm_reachable") is False:
            conds["vlm_unavailable"] = {
                "kind": "vlm_unavailable",
                "severity": "warning",
                "camera_id": "",
                "message": f"VLM 不可达：{health.get('vlm_error') or '探测失败'}",
                "details": {
                    "vlm_error": health.get("vlm_error", ""),
                    "vlm_queue": health.get("vlm_queue"),
                },
            }

        # 录像存储水位：critical 与 warning 共用同一条 disk_watermark 条件，
        # 同时越线时只保留 critical，避免重复告警。
        if isinstance(storage, dict):
            limit = float(storage.get("limit_bytes") or 0.0)
            used = float(storage.get("clips_bytes") or 0.0)
            ratio = storage.get("ratio")
            if ratio is None:
                ratio = (used / limit) if limit > 0 else 0.0
            ratio = float(ratio or 0.0)
            warn_r = float(getattr(settings, "health_disk_warn_ratio", 0.8) or 0.8)
            crit_r = float(getattr(settings, "health_disk_critical_ratio", 0.95) or 0.95)
            if ratio >= crit_r or ratio >= warn_r:
                severity = "critical" if ratio >= crit_r else "warning"
                conds["disk_watermark"] = {
                    "kind": "disk_watermark",
                    "severity": severity,
                    "camera_id": "",
                    "message": (
                        f"录像片段存储水位 {ratio * 100:.0f}%（{used / (1024 * 1024):.1f}MB / "
                        f"{limit / (1024 * 1024):.0f}MB，{severity}）"
                    ),
                    "details": {
                        "ratio": round(ratio, 4),
                        "clips_bytes": int(used),
                        "limit_bytes": int(limit),
                        "clip_files": storage.get("clip_files", 0),
                    },
                }
        return conds

    # ---------------------------------------------------------------- evaluate
    def evaluate(
        self,
        status_rows: list[Any],
        health: dict[str, Any] | None = None,
        storage: dict[str, Any] | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """评估健康状态并返回 {alerts, pending, recovered, sustain_s, checked_at}。"""
        now_ts = float(now if now is not None else self._now_fn())
        conds = self._conditions(status_rows, health, storage)
        sustain = max(0.0, float(self.settings.health_sustain_s or 0.0))

        with self._lock:
            for key, cond in conds.items():
                track = self._tracks.get(key)
                if track is None:
                    track = {"key": key, "since": now_ts}
                    self._tracks[key] = track
                track["last_seen"] = now_ts
                track.update(cond)
                held = max(0.0, now_ts - float(track["since"]))
                track["held_s"] = round(held, 1)
                # VLM 不可达：短时为 warning，持续超过 2 倍阈值升级 critical
                if track.get("kind") == "vlm_unavailable":
                    if sustain > 0 and held >= sustain * 2:
                        track["severity"] = "critical"
                    elif track.get("severity") != "critical":
                        track["severity"] = "warning"

            for key in list(self._tracks):
                if key in conds:
                    continue
                track = self._tracks.pop(key)
                # 只有已进入 alerts 的条件消失才记恢复；尚未达持续阈值的抖动直接丢弃
                if float(track.get("held_s", 0.0)) < sustain:
                    continue
                self._recoveries.append({
                    "key": key,
                    "kind": track.get("kind", ""),
                    "camera_id": track.get("camera_id", ""),
                    "message": track.get("message", ""),
                    "since": epoch_to_local_iso(track.get("since")),
                    "recovered_at": epoch_to_local_iso(now_ts),
                    "duration_s": round(max(0.0, float(track.get("last_seen", now_ts)) - float(track.get("since", now_ts))), 1),
                })
            self._recoveries = self._recoveries[-50:]

            alerts: list[dict[str, Any]] = []
            pending: list[dict[str, Any]] = []
            for track in self._tracks.values():
                held = float(track.get("held_s", 0.0))
                item = {
                    "key": track["key"],
                    "kind": track.get("kind", ""),
                    "severity": track.get("severity", "warning"),
                    "camera_id": track.get("camera_id", ""),
                    "message": track.get("message", ""),
                    "since": epoch_to_local_iso(track.get("since")),
                    "last_seen": epoch_to_local_iso(track.get("last_seen")),
                    "held_s": held,
                    "details": track.get("details", {}),
                }
                if held >= sustain:
                    alerts.append(item)
                else:
                    pending.append(item)
            recoveries = list(self._recoveries)

        alerts.sort(key=lambda a: (0 if a["severity"] == "critical" else 1, a["kind"], a["camera_id"]))
        pending.sort(key=lambda a: (a["kind"], a["camera_id"]))
        return {
            "alerts": alerts,
            "pending": pending,
            "recovered": recoveries,
            "sustain_s": sustain,
            "checked_at": epoch_to_local_iso(now_ts),
        }

    def reset(self) -> None:
        with self._lock:
            self._tracks.clear()
            self._recoveries.clear()
