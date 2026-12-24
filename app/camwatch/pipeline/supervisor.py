"""管道总管：把数据库里的配置变成正在跑的 CameraWorker。

职责边界：
  - 不碰视觉算法，只负责"按配置创建 / 热更新 / 启停"worker。
  - 配置变化用签名比对发现：摄像头字段或它用到的规则参数一变，就重建该 worker。
  - 用户手动 start 过的摄像头记在 _desired 里，配置热更新后自动恢复运行。

为什么用"重建"而不是"改参数"：worker 内部有流、线程池、环形缓冲，
就地改参数容易出现"一半新一半旧"的状态；重建慢一点，但语义干净。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable

from ..config import Settings
from ..models import Camera, CameraStatus, EventRule, Incident, PipelineState
from ..storage import Storage
from ..vision.detector import Detector
from ..vision.vlm import VlmAnalyzer
from .sampler import CameraWorker

logger = logging.getLogger(__name__)

# 摄像头级 overrides 白名单。只允许"采样节奏 / 阈值 / 开关 / 提示词"类参数，
# 不允许覆盖 id、trigger_mode、enabled 等决定规则身份与状态机语义的字段。
OVERRIDE_FIELDS: frozenset[str] = frozenset({
    "trigger_classes", "object_min_confidence",
    "idle_interval_s", "active_interval_s", "pre_buffer_s", "window_s", "vlm_max_frames",
    "vlm_prompt", "vlm_schema", "confidence_threshold",
    "verdict_key", "verdict_value", "confidence_key",  # P2：VLM 输出契约一致性
    "cooldown_s", "severity", "save_evidence",
    "use_pose", "pose_fall_threshold", "pose_confirm_s",
    "use_face", "face_threshold", "face_min_px", "face_empty_as_stranger", "face_authoritative",
    "motion_hold_s", "motion_threshold", "candidate_first", "candidate_notify",  # C1/C2（trigger_mode 仍不可覆盖）
})


def validate_overrides(overrides: dict[str, Any] | None) -> dict[str, Any]:
    """校验摄像头级 overrides：白名单 + 用 EventRule 做类型校验。

    非法键或非法值抛 ValueError（pydantic ValidationError 是其子类），
    供 API 层转成 400，而不是等到 worker 运行期才炸。
    """
    if not overrides:
        return {}
    bad = sorted(set(overrides) - OVERRIDE_FIELDS)
    if bad:
        raise ValueError(f"不允许覆盖的字段: {', '.join(bad)}；可用字段见 OVERRIDE_FIELDS")
    data = EventRule(name="_override_check").model_dump()
    data.update(overrides)
    EventRule.model_validate(data)
    return dict(overrides)


class Supervisor:
    def __init__(
        self,
        settings: Settings,
        db: Storage,
        detector: Detector | None,
        vlm: VlmAnalyzer,
        *,
        stream_factory: Callable[[], Any] | None = None,
        track_factory: Callable[[], Any] | None = None,
        pose: Any = None,
        face: Any = None,
        on_incident: Callable[[Incident], Any] | None = None,
        recorder: Any = None,
        face_gate_policy: Any = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.detector = detector
        self.vlm = vlm
        self.pose = pose
        self.face = face
        self.face_gate_policy = face_gate_policy
        self.stream_factory = stream_factory
        self.track_factory = track_factory
        self.on_incident = on_incident
        # 事件触发录像管理器（与 worker 共享；None=不录制）
        self.recorder = recorder

        self.workers: dict[str, CameraWorker] = {}
        self._signatures: dict[str, str] = {}
        self._desired: set[str] = set()
        # 1.5：组件热重载代数；进入签名使 rebuild_all() 能强制重建全部 worker
        self._epoch = 0
        self._lock = threading.RLock()

    @property
    def component_lock(self) -> threading.RLock:
        """组件热重载与 worker 配置变更共用的互斥锁（与 sync/rebuild_all 同一把 RLock）。"""
        return self._lock

    # ---------------------------------------------------------------- sync
    def sync(self, autostart: bool | None = None) -> dict[str, str]:
        """按数据库当前配置对齐 worker 集合，返回 {camera_id: state}。"""
        start_all = self.settings.auto_start if autostart is None else autostart
        with self._lock:
            cameras = {c.id: c for c in self.db.list_cameras()}
            rules = {r.id: r for r in self.db.list_rules()}

            for cam in cameras.values():
                resolved = self._resolve_rules(cam, rules)
                if not cam.enabled or not resolved:
                    self._drop(cam.id)
                    continue

                sig = self._signature_for(cam, resolved)
                if self._signatures.get(cam.id) == sig and cam.id in self.workers:
                    continue

                was_running = cam.id in self._desired
                # 重建前先导出旧 worker 的未到期冷却，重建后按 rule_id 迁移回去。
                # 否则改一次规则/摄像头配置就会把在途冷却清零（冷却状态是纯内存字段）。
                old = self.workers.get(cam.id)
                saved_cooldowns = old.export_cooldowns() if old is not None else {}
                self._drop(cam.id)
                worker = self._build_worker(cam, resolved)
                self.workers[cam.id] = worker
                self._signatures[cam.id] = sig
                migrated = worker.restore_cooldowns(saved_cooldowns)
                if migrated:
                    logger.info("冷却迁移 camera=%s rules=%d", cam.name, migrated)
                if start_all or was_running:
                    self._desired.add(cam.id)
                    worker.start()
                logger.info("worker 已创建: %s (rules=%d)", cam.name, len(resolved))

            # 删除已被移除的摄像头
            for cid in list(self.workers):
                if cid not in cameras:
                    self._drop(cid)

            # 停用的摄像头不应留在 _desired 里
            self._desired &= set(self.workers)
            return {cid: w.get_status().state.value for cid, w in self.workers.items()}

    def rebuild_all(self) -> dict[str, str]:
        """强制重建全部 worker（组件热重载后调用）；保留运行意图与未到期冷却。"""
        with self._lock:
            self._epoch += 1
            return self.sync()

    def _drop(self, camera_id: str) -> None:
        w = self.workers.pop(camera_id, None)
        self._signatures.pop(camera_id, None)
        if w is not None:
            w.stop()
            self.db.set_camera_status(camera_id, PipelineState.STOPPED.value)

    @staticmethod
    def _resolve_rules(cam: Camera, rules: dict[str, EventRule]) -> list[EventRule]:
        """展开摄像头启用的规则，并把摄像头级 overrides 应用到规则参数上。"""
        out: list[EventRule] = []
        for cr in cam.rules:
            base = rules.get(cr.rule_id)
            if base is None or not base.enabled or not cr.enabled:
                continue
            try:
                clean = validate_overrides(cr.overrides)
            except ValueError as exc:
                logger.warning(
                    "摄像头 %s 规则 %s 的 overrides 非法，已忽略: %s", cam.id, cr.rule_id, exc
                )
                clean = {}
            if clean:
                out.append(EventRule.model_validate({**base.model_dump(), **clean}))
            else:
                out.append(base)
        return out

    @staticmethod
    def _signature(cam: Camera, rules: list[EventRule]) -> str:
        payload = {
            "camera": cam.model_dump(),
            "rules": sorted((r.model_dump() for r in rules), key=lambda d: d["id"]),
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)

    def _signature_for(self, cam: Camera, rules: list[EventRule]) -> str:
        """签名 + 重载代数：配置字段变化或组件热重载后都必须重建 worker。"""
        return f"{self._signature(cam, rules)}|epoch={self._epoch}"

    def _camera_component(
        self, cam: Camera, kind: str, default_obj: Any
    ) -> tuple[Any, Any | None]:
        """按摄像头解析覆盖组件（pose/face/face_gate）：覆盖优先，失败回退全局。

        返回 ``(实际使用组件, 需要随 worker 关闭的覆盖实例或 None)``。
        """
        from .. import registry
        from ..overrides import camera_override

        name = camera_override(cam, kind)
        if not name:
            return default_obj, None
        s = self.settings
        try:
            comp, _declared, resolved = registry.build_component_info(
                kind, name, s, default=registry.DEFAULT_IMPL[kind],
                wrap_guard=True,
                guard_kwargs={
                    "failure_threshold": s.component_guard_threshold,
                    "cooldown_s": s.component_guard_cooldown_s,
                    "close_timeout_s": s.component_guard_close_timeout_s,
                },
            )
        except Exception as exc:  # noqa: BLE001 - 单路覆盖失败回退全局
            logger.warning(
                "摄像头 %s 的 %s 覆盖实现 %r 不可用，回退全局实现: %s",
                cam.name, kind, name, exc,
            )
            return default_obj, None
        logger.info("摄像头 %s 使用按路覆盖的 %s 实现 %r", cam.name, kind, resolved)
        return comp, comp

    def _build_worker(self, cam: Camera, resolved: list[EventRule]) -> CameraWorker:
        """构建 CameraWorker，按摄像头覆盖注入 pose/face/face_gate 并记录待关闭实例。"""
        pose, pose_owned = self._camera_component(cam, "pose", self.pose)
        face, face_owned = self._camera_component(cam, "face", self.face)
        gate, gate_owned = self._camera_component(cam, "face_gate", self.face_gate_policy)
        extras = [x for x in (pose_owned, face_owned, gate_owned) if x is not None]
        return CameraWorker(
            cam,
            resolved,
            self.settings,
            self.db,
            self.detector,
            self.vlm,
            stream_factory=self.stream_factory,
            track_factory=self.track_factory,
            pose=pose,
            face=face,
            on_incident=self.on_incident,
            recorder=self.recorder,
            face_gate_policy=gate,
            extra_closers=extras,
        )

    # ---------------------------------------------------------------- start / stop
    def start_camera(self, camera_id: str) -> bool:
        with self._lock:
            cam = self.db.get_camera(camera_id)
            if cam is None:
                return False
            rules = {r.id: r for r in self.db.list_rules()}
            resolved = self._resolve_rules(cam, rules)
            if not resolved:
                logger.warning("摄像头 %s 没有可用规则，未启动", camera_id)
                return False
            worker = self.workers.get(camera_id)
            if worker is None or self._signatures.get(camera_id) != self._signature_for(cam, resolved):
                # 同样在重建前导出旧冷却，避免手动启停/签名变化时丢失在途冷却。
                saved_cooldowns = worker.export_cooldowns() if worker is not None else {}
                self._drop(camera_id)
                worker = self._build_worker(cam, resolved)
                self.workers[camera_id] = worker
                self._signatures[camera_id] = self._signature_for(cam, resolved)
                migrated = worker.restore_cooldowns(saved_cooldowns)
                if migrated:
                    logger.info("冷却迁移 camera=%s rules=%d", cam.name, migrated)
            self._desired.add(camera_id)
            worker.start()
            return True

    def stop_camera(self, camera_id: str) -> bool:
        with self._lock:
            self._desired.discard(camera_id)
            worker = self.workers.get(camera_id)
            if worker is None:
                self.db.set_camera_status(camera_id, PipelineState.STOPPED.value)
                return False
            worker.stop()
            return True

    def reset_cooldown(self, camera_id: str, rule_id: str) -> dict[str, Any]:
        """立即重置某条规则的冷却；worker 未运行时也清理库记录。"""
        with self._lock:
            worker = self.workers.get(camera_id)
        if worker is None:
            self.db.delete_cooldown(camera_id, rule_id)
            return {
                "camera_id": camera_id, "rule_id": rule_id,
                "was_cooling": False, "reset": True,
                "remaining_s": 0.0, "reason": "worker_not_running",
            }
        return worker.reset_cooldown(rule_id)

    def reset_camera_cooldowns(self, camera_id: str) -> dict[str, Any]:
        """按摄像头重置全部规则冷却；worker 未运行时也只清该摄像头的库记录。"""
        with self._lock:
            worker = self.workers.get(camera_id)
        if worker is not None:
            return worker.reset_cooldowns()

        # 停用/未启动的摄像头没有内存 runtime，但仍可能有历史库记录。
        rule_ids = self.db.get_cooldown_rule_ids(camera_id)
        for rule_id in rule_ids:
            self.db.delete_cooldown(camera_id, rule_id)
        return {
            "camera_id": camera_id,
            "reset": True,
            "reset_count": len(rule_ids),
            "was_cooling_count": 0,
            "rules": [
                {
                    "camera_id": camera_id, "rule_id": rule_id,
                    "was_cooling": False, "reset": True,
                    "remaining_s": 0.0, "reason": "worker_not_running",
                }
                for rule_id in rule_ids
            ],
        }

    def stop_all(self) -> None:
        with self._lock:
            for cid in list(self.workers):
                self._drop(cid)
            self._desired.clear()

    # ---------------------------------------------------------------- status
    def get_status(self, camera_id: str) -> CameraStatus | None:
        w = self.workers.get(camera_id)
        return w.get_status() if w else None

    def latest_frame(self, camera_id: str) -> Any | None:
        """实时监控取帧：复用运行中 worker 的共享帧源，不额外拉流。

        worker 不存在（未启动/已停用）或还没出帧时返回 None。
        """
        w = self.workers.get(camera_id)
        return w.latest_frame() if w is not None else None

    def all_status(self) -> list[CameraStatus]:
        """运行中的 worker 用实时状态；未启动的摄像头补一条 stopped。"""
        out: list[CameraStatus] = []
        with self._lock:
            for cam in self.db.list_cameras():
                w = self.workers.get(cam.id)
                if w is not None:
                    out.append(w.get_status())
                else:
                    out.append(
                        CameraStatus(
                            camera_id=cam.id,
                            camera_name=cam.name,
                            state=PipelineState.STOPPED,
                            message="未启动" if cam.enabled else "已停用",
                        )
                    )
        return out
