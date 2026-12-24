"""外部传感器输入与 VLM 融合（M6）。

边界（可选仓储能力 ``SensorRepository``，不并入 ``Storage``）：
  - 输入：HTTP ``POST /api/sensors/events`` 与可选 MQTT 订阅（``sensor_mqtt.py``），形状
    统一为 ``SensorReadingBase``（space_id/sensor_id/kind/state/zone_id/source/ts）；
  - 持久化：历史事件 ``sensor_events`` + 每个（空间, sensor_id）最新状态
    ``sensor_states``（schema v6）；迟到旧读数只留历史、不回退状态也不触发融合；
  - 融合（``ZoneEvaluator`` + ``fuse_verdict``）：按空间 + 区域类型匹配绑定到 schedule
    规则（窗户/漏水）的区域，把传感器状态镜像到对应 worker 规则运行时：
      * 传感器变为 active（wet/open）→ 置 ``sensor_force_check`` 跳过本轮无变化门控
        立即送 VLM 复核；
      * VLM 未命中但传感器 active → 按传感器结论判定为事件（raw.sensor_fusion 标注）；
      * VLM 命中但传感器未触发 → 保留事件并标注 conflict；
      * 传感器 inactive 且上一判定为命中（active→inactive 翻转）→ 也强制复核一次，
        便于尽快发现恢复；
  - 输入成功后在事件总线派发 ``sensor`` 事件（payload 含 fusion 应用目标），失败只告警；
  - 仓储缺失时服务 ``available=False``、``/api/sensors*`` 503、``/api/health`` 的
    ``sensors.available=false``；删除空间级联清理其传感器事件与状态。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from .models import (
    SENSOR_EVENT,
    SENSOR_ZONE_KINDS,
    SensorEvent,
    SensorReadingBase,
    SensorState,
    now_iso,
)
from .sensor_mqtt import SensorMqttSubscriber
from .timeutil import iso_to_epoch
from .vision.vlm import VlmVerdict

__all__ = [
    "SENSOR_REPO_METHODS", "has_sensor_repository", "sensor_health",
    "cleanup_space_sensors", "apply_reading_to_runtime", "apply_state_to_runtime",
    "clear_runtime_sensor", "restore_rule_sensors", "fuse_verdict",
    "ZoneEvaluator", "SensorFusionService",
]

logger = logging.getLogger(__name__)

SENSOR_REPO_METHODS = (
    "add_sensor_event", "list_sensor_events", "list_sensor_states",
    "get_sensor_state", "save_sensor_state", "delete_sensor_state",
    "delete_sensors_for_space",
)

_ZONE_SENSOR_KIND = {zone_kind: sensor_kind for sensor_kind, zone_kind in SENSOR_ZONE_KINDS.items()}


def has_sensor_repository(db: Any) -> bool:
    """按方法可调用性探测可选仓储能力 ``SensorRepository``（不要求继承）。"""
    return db is not None and all(
        callable(getattr(db, name, None)) for name in SENSOR_REPO_METHODS
    )


def sensor_health(db: Any) -> dict[str, Any]:
    """``/api/health`` 的 ``sensors`` 基础段落：可选能力可用性与事件/状态计数。"""
    info: dict[str, Any] = {"available": False, "events": 0, "states": 0, "error": ""}
    if not has_sensor_repository(db):
        info["error"] = "当前存储后端未实现 SensorRepository 可选能力"
        return info
    try:
        info["events"] = len(db.list_sensor_events(limit=1000))
        info["states"] = len(db.list_sensor_states())
        info["available"] = True
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"传感器仓储读取失败: {exc}"
    return info


def cleanup_space_sensors(db: Any, space_id: str) -> int:
    """空间删除级联：清掉该空间传感器事件与状态（无仓储能力跳过；失败只告警）。"""
    if not has_sensor_repository(db):
        return 0
    try:
        return int(db.delete_sensors_for_space(space_id) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理空间传感器数据失败 space=%s: %s", space_id, exc)
        return 0


# --------------------------------------------------------------------------- 运行时镜像
def clear_runtime_sensor(rt: Any) -> None:
    """清空规则运行时上的传感器上下文（区域切换/状态重置时调用）。"""
    rt.sensor_active = None
    rt.sensor_id = ""
    rt.sensor_kind = ""
    rt.sensor_state = ""
    rt.sensor_zone_id = ""
    rt.sensor_ts = ""
    rt.sensor_force_check = False


def _set_runtime_fields(
    rt: Any, *, active: bool, sensor_id: str, kind: str, state: str,
    zone_id: str, ts: str,
) -> None:
    rt.sensor_active = bool(active)
    rt.sensor_id = str(sensor_id or "")
    rt.sensor_kind = str(kind or "")
    rt.sensor_state = str(state or "")
    rt.sensor_zone_id = str(zone_id or "")
    rt.sensor_ts = str(ts or "")


def apply_reading_to_runtime(rt: Any, reading: SensorReadingBase) -> bool:
    """把传感器读数镜像到规则运行时，返回是否要求下一轮强制复核。

    触发强制复核：变为 active（含首次 active）；或 active→inactive 且当前持有一个
    命中态 ``last_verdict is True``（尽快确认恢复）。重复同一状态不强制，避免刷 VLM。
    """
    prev = getattr(rt, "sensor_active", None)
    active = bool(reading.active)
    _set_runtime_fields(
        rt, active=active, sensor_id=reading.sensor_id, kind=reading.kind,
        state=reading.state, zone_id=reading.zone_id, ts=reading.ts,
    )
    forced = False
    if active and prev is not True:
        forced = True
    elif (not active) and prev is True and getattr(rt, "last_verdict", None) is True:
        forced = True
    if forced:
        rt.sensor_force_check = True
    return forced


def apply_state_to_runtime(rt: Any, state: SensorState, *, zone_id: str) -> None:
    """worker 启动时把持久化的传感器状态恢复到规则运行时（不触发强制复核）。"""
    _set_runtime_fields(
        rt, active=state.active, sensor_id=state.sensor_id, kind=state.kind,
        state=state.state, zone_id=zone_id or state.zone_id, ts=state.last_ts,
    )


def _is_schedule(rule: Any) -> bool:
    mode = getattr(rule, "trigger_mode", "")
    return str(getattr(mode, "value", mode)) == "schedule"


def _binding_zone(db: Any, camera_id: str, rule_id: str) -> Any | None:
    """取该摄像头+规则当前生效的启用绑定区域（启用绑定 + 启用区域）。"""
    for binding in db.list_zone_bindings(camera_id=camera_id, rule_id=rule_id):
        if not bool(getattr(binding, "enabled", True)):
            continue
        zone = db.get_zone(binding.zone_id)
        if zone is not None and bool(zone.enabled):
            return zone
    return None


def restore_rule_sensors(db: Any, camera_id: str, runtimes: dict[str, Any]) -> None:
    """worker 初始化时恢复绑定区域的传感器最新状态（按空间匹配，取最近更新的一条）。"""
    if not has_sensor_repository(db):
        return
    try:
        cam = db.get_camera(camera_id)
        space_id = str(getattr(cam, "space_id", "") or "") if cam is not None else ""
        if not space_id:
            return
        states = db.list_sensor_states(space_id=space_id)
        for rule_id, rt in runtimes.items():
            if not _is_schedule(rt.rule):
                continue
            zone = _binding_zone(db, camera_id, rule_id)
            if zone is None:
                continue
            sensor_kind = _ZONE_SENSOR_KIND.get(str(getattr(zone, "kind", "") or ""))
            if not sensor_kind:
                continue
            for state in states:  # list_sensor_states 已按 updated_at DESC 排序
                if state.kind != sensor_kind:
                    continue
                if state.zone_id and state.zone_id != zone.id:
                    continue
                apply_state_to_runtime(rt, state, zone_id=zone.id)
                break
    except Exception as exc:  # noqa: BLE001 - 读取失败不阻断 worker 启动
        logger.warning("恢复规则传感器状态失败 camera=%s: %s", camera_id, exc)


# --------------------------------------------------------------------------- 融合
def fuse_verdict(
    rt: Any, verdict: VlmVerdict, rule: Any
) -> tuple[VlmVerdict, dict[str, Any] | None]:
    """按规则运行时的传感器上下文融合 VLM 判定，返回 (新 verdict, gate note)。

    无传感器上下文（``rt.sensor_active is None``）原样返回且 note 为 None；有上下文时
    在 ``raw["sensor_fusion"]`` 保留 VLM 原判与融合类型，供证据审计。
    """
    active = getattr(rt, "sensor_active", None)
    if active is None:
        return verdict, None
    sensor = {
        "sensor_id": str(getattr(rt, "sensor_id", "") or ""),
        "kind": str(getattr(rt, "sensor_kind", "") or ""),
        "state": str(getattr(rt, "sensor_state", "") or ""),
        "zone_id": str(getattr(rt, "sensor_zone_id", "") or ""),
        "ts": str(getattr(rt, "sensor_ts", "") or ""),
    }
    note: dict[str, Any] = {**sensor, "active": bool(active), "fusion": ""}
    raw = dict(verdict.raw or {})
    is_event = bool(verdict.is_event)
    if active and not is_event:
        orig_reason = (verdict.reason or "").strip() or "(空)"
        forced = max(
            float(verdict.confidence or 0.0),
            float(getattr(rule, "confidence_threshold", 0.0) or 0.0),
        )
        raw["sensor_fusion"] = {
            "override": True, "sensor_active": True,
            "vlm_is_event": False, "vlm_confidence": verdict.confidence,
            "vlm_reason": orig_reason, "confidence_raised_to": forced,
            **sensor,
        }
        note["fusion"] = "override"
        verdict = replace(
            verdict, is_event=True, confidence=forced,
            reason=(
                f"传感器确认（{sensor['sensor_id']}={sensor['state']}）且 VLM 原判未命中"
                f"（{orig_reason}），按传感器结论判定为事件"
            ),
            raw=raw,
        )
    elif active and is_event:
        raw["sensor_fusion"] = {
            "override": False, "sensor_active": True, "agreement": True, **sensor,
        }
        note["fusion"] = "agree"
        verdict = replace(verdict, raw=raw)
    elif (not active) and is_event:
        raw["sensor_fusion"] = {
            "override": False, "sensor_active": False, "conflict": True, **sensor,
        }
        note["fusion"] = "conflict"
        verdict = replace(verdict, raw=raw)
    else:
        raw["sensor_fusion"] = {
            "override": False, "sensor_active": False, "consistent": True, **sensor,
        }
        note["fusion"] = "inactive"
        verdict = replace(verdict, raw=raw)
    return verdict, note


class ZoneEvaluator:
    """传感器融合目标解析与运行时镜像：把读数匹配到绑定的 schedule 规则并应用。"""

    def __init__(
        self, settings: Any, db: Any,
        *, worker_lookup: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._worker_lookup = worker_lookup

    def _workers(self) -> dict[str, Any]:
        if self._worker_lookup is None:
            return {}
        try:
            workers = self._worker_lookup() or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 worker 列表失败: %s", exc)
            return {}
        return workers if isinstance(workers, dict) else {}

    def targets(self, reading: SensorReadingBase) -> list[dict[str, Any]]:
        """返回读数匹配的融合目标。

        逐层过滤：仓库具备传感器能力 → 读数类型映射到区域类型 → 启用的绑定 →
        启用且类型匹配的区域 → reading.zone_id 精确匹配（若读数携带）→
        同空间且启用的 schedule 规则。
        """
        if not has_sensor_repository(self.db):
            return []
        # 只有已映射类型的读数参与融合（如 presence 读数只匹配 presence 区域）。
        zone_kind = SENSOR_ZONE_KINDS.get(reading.kind, "")
        if not zone_kind:
            return []
        try:
            bindings = self.db.list_zone_bindings()
            zones = {z.id: z for z in self.db.list_zones(reading.space_id)}
            cameras = {c.id: c for c in self.db.list_cameras()}
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取区域绑定失败 space=%s: %s", reading.space_id, exc)
            return []
        out: list[dict[str, Any]] = []
        for binding in bindings:
            if not bool(getattr(binding, "enabled", True)):
                continue
            zone = zones.get(binding.zone_id)
            if zone is None or not bool(zone.enabled) or zone.kind != zone_kind:
                continue
            # 读数指定 zone_id 时只融合该区域，避免同空间同类读数误触发其他绑定。
            if reading.zone_id and zone.id != reading.zone_id:
                continue
            cam = cameras.get(binding.camera_id)
            if cam is None or str(cam.space_id or "") != reading.space_id:
                continue
            try:
                rule = self.db.get_rule(binding.rule_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取规则失败 rule=%s: %s", binding.rule_id, exc)
                continue
            # 融合只作用于 schedule 规则：常开规则不由传感器读数联动。
            if rule is None or not bool(rule.enabled) or not _is_schedule(rule):
                continue
            out.append({
                "binding_id": binding.id, "zone_id": zone.id,
                "camera_id": binding.camera_id, "rule_id": binding.rule_id,
            })
        return out

    def apply(self, reading: SensorReadingBase) -> dict[str, Any]:
        """把读数应用到匹配目标对应的 worker 运行时，返回应用/强制计数摘要。"""
        matched = self.targets(reading) if bool(getattr(
            self.settings, "sensor_fusion_enabled", True
        )) else []
        workers = self._workers()
        applied: list[dict[str, Any]] = []
        forced_count = 0
        for target in matched:
            worker = workers.get(target["camera_id"])
            runtimes = getattr(worker, "runtimes", None) if worker is not None else None
            rt = runtimes.get(target["rule_id"]) if isinstance(runtimes, dict) else None
            if rt is None:
                continue
            prev_zone = str(getattr(rt, "sensor_zone_id", "") or "")
            prev_active = getattr(rt, "sensor_active", None)
            forced = apply_reading_to_runtime(rt, reading)
            rt.sensor_zone_id = target["zone_id"]
            # 绑定区域变化（或首次建立上下文）：上一段区域下的命中态不再代表当前区域，
            # 状态持久化基线也按区域变化重置（与 M5 区域切换口径一致）。
            if prev_zone and prev_zone != target["zone_id"]:
                rt.last_verdict = None
                forced = True
                rt.sensor_force_check = True
            if forced:
                forced_count += 1
            applied.append({
                **target, "forced": bool(forced), "active": bool(reading.active),
                "prev_active": prev_active,
            })
        return {"matched": len(matched), "applied": applied, "forced": forced_count}


# --------------------------------------------------------------------------- 服务
class SensorFusionService:
    """传感器输入服务：校验/持久化/事件总线派发/融合镜像 + 可选 MQTT 订阅。"""

    def __init__(
        self,
        settings: Any,
        db: Any,
        event_bus: Any | None = None,
        *,
        worker_lookup: Callable[[], dict[str, Any]] | None = None,
        mqtt_subscriber: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self._repo: Any = db if has_sensor_repository(db) else None
        self.repository_error = (
            "" if self._repo is not None
            else "当前存储实现未提供 SensorRepository 可选能力（传感器输入不可持久化）"
        )
        self.evaluator = ZoneEvaluator(settings, db, worker_lookup=worker_lookup)
        self._mqtt = (
            mqtt_subscriber if mqtt_subscriber is not None
            else SensorMqttSubscriber(settings, self)
        )
        self._lock = threading.RLock()
        self._ingested = 0
        self._stale = 0
        self._emitted = 0
        self._fusion_forced = 0
        self._last_error = ""
        self._last_ingest_ts = ""

    # ------------------------------------------------------------- 生命周期
    @property
    def available(self) -> bool:
        return self._repo is not None

    @property
    def fusion_enabled(self) -> bool:
        return bool(getattr(self.settings, "sensor_fusion_enabled", True))

    def start(self) -> None:
        """按配置启动传感器 MQTT 订阅（仓储不可用或未启用时跳过；幂等）。"""
        if not self.available or not bool(getattr(self.settings, "sensor_mqtt_enabled", False)):
            return
        start = getattr(self._mqtt, "start", None)
        if callable(start):
            start()

    def close(self) -> None:
        close = getattr(self._mqtt, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 - 关闭阶段失败不阻断清理
                logger.warning("关闭传感器 MQTT 订阅失败: %s", exc)

    def _record_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message[:300]

    # ------------------------------------------------------------- 输入
    def ingest_payload(self, payload: Any, *, source: str = "http") -> dict[str, Any]:
        """HTTP/MQTT 原始载荷入口：校验为 SensorReadingBase 后写入（校验失败抛 ValueError）。"""
        if self._repo is None:
            raise RuntimeError(self.repository_error)
        if not isinstance(payload, Mapping):
            raise ValueError("传感器载荷必须为 JSON 对象")
        data = dict(payload)
        if source and not str(data.get("source") or "").strip():
            data["source"] = source
        reading = SensorReadingBase(**data)
        return self.ingest(reading)

    def ingest(self, reading: SensorReadingBase) -> dict[str, Any]:
        """写入一条读数：校验空间/区域 → 落历史与最新状态 → 镜像融合 → 派发 sensor 事件。"""
        if self._repo is None:
            raise RuntimeError(self.repository_error)
        try:
            self._validate_refs(reading)
            event = SensorEvent(**reading.model_dump(exclude={"active"}))
            self._repo.add_sensor_event(event)
            # 乱序/重复上报的陈旧读数只落历史表，不覆盖最新状态、不触发融合与事件派发，
            # 防止旧值把已更新的告警状态回退。
            previous = self._repo.get_sensor_state(reading.space_id, reading.sensor_id)
            if self._is_stale(previous, event):
                with self._lock:
                    self._ingested += 1
                    self._stale += 1
                    self._last_ingest_ts = now_iso()
                return {
                    "ok": True, "stale": True, "emitted": False,
                    "event": event.model_dump(mode="json"),
                    "state": previous.model_dump(mode="json") if previous is not None else None,
                    "fusion": {"matched": 0, "applied": [], "forced": 0},
                }
            state = SensorState(
                space_id=reading.space_id, sensor_id=reading.sensor_id,
                zone_id=reading.zone_id, kind=reading.kind, state=reading.state,
                source=reading.source, last_ts=event.ts, updated_at=now_iso(),
            )
            # 先持久化最新状态，再镜像到规则融合器并派发 sensor 事件；
            # 融合器按规则绑定的空间/区域把读数转成 force_check 等信号。
            self._repo.save_sensor_state(state)
            fusion = self.evaluator.apply(event)
            emitted = self._emit_sensor(event, fusion)
            with self._lock:
                self._ingested += 1
                self._last_ingest_ts = now_iso()
                if fusion.get("forced"):
                    self._fusion_forced += int(fusion["forced"])
            return {
                "ok": True, "stale": False, "emitted": emitted,
                "event": event.model_dump(mode="json"),
                "state": state.model_dump(mode="json"),
                "fusion": fusion,
            }
        except Exception as exc:
            self._record_error(f"传感器输入失败: {exc}")
            raise

    def _validate_refs(self, reading: SensorReadingBase) -> None:
        if self.db.get_space(reading.space_id) is None:
            raise ValueError("space_id 不存在")
        if not reading.zone_id:
            return
        get_zone = getattr(self.db, "get_zone", None)
        if not callable(get_zone):
            return  # 存储未实现 ZoneRepository 时 zone_id 仅作透传标注，不阻断输入
        zone = get_zone(reading.zone_id)
        if zone is None:
            raise ValueError("zone_id 不存在")
        if str(zone.space_id or "") != reading.space_id:
            raise ValueError("区域与传感器不在同一空间")
        expected = SENSOR_ZONE_KINDS.get(reading.kind, "")
        if str(zone.kind or "") != expected:
            raise ValueError(
                f"区域类型 {zone.kind} 与传感器类型 {reading.kind} 不匹配"
            )

    @staticmethod
    def _is_stale(previous: SensorState | None, event: SensorEvent) -> bool:
        if previous is None or not previous.last_ts:
            return False
        old_epoch = iso_to_epoch(previous.last_ts)
        new_epoch = iso_to_epoch(event.ts)
        if old_epoch is None or new_epoch is None:
            return False
        return new_epoch < old_epoch

    def _emit_sensor(self, event: SensorEvent, fusion: dict[str, Any]) -> bool:
        if self.event_bus is None:
            return False
        payload = {
            "event": SENSOR_EVENT,
            "event_id": event.id,
            "space_id": event.space_id,
            "zone_id": event.zone_id,
            "sensor_id": event.sensor_id,
            "kind": event.kind,
            "state": event.state,
            "active": bool(event.active),
            "source": event.source,
            "ts": event.ts,
            "fusion": fusion.get("applied", []),
        }
        try:
            self.event_bus.emit(SENSOR_EVENT, payload)
        except Exception as exc:  # noqa: BLE001 - 总线关闭/订阅者异常不影响输入
            self._record_error(f"派发 sensor 事件失败: {exc}")
            logger.warning("派发 sensor 事件失败: %s", exc)
            return False
        with self._lock:
            self._emitted += 1
        return True

    # ------------------------------------------------------------- 查询/管理
    def list_events(
        self, *, space_id: str | None = None, zone_id: str | None = None,
        sensor_id: str | None = None, kind: str | None = None, limit: int = 100,
    ) -> list[SensorEvent]:
        if self._repo is None:
            return []
        return list(self._repo.list_sensor_events(
            space_id=space_id, zone_id=zone_id, sensor_id=sensor_id,
            kind=kind, limit=max(1, min(int(limit), 1000)),
        ))

    def list_states(
        self, *, space_id: str | None = None, zone_id: str | None = None,
        kind: str | None = None,
    ) -> list[SensorState]:
        if self._repo is None:
            return []
        return list(self._repo.list_sensor_states(
            space_id=space_id, zone_id=zone_id, kind=kind
        ))

    def reset_state(self, space_id: str, sensor_id: str) -> dict[str, Any]:
        """清除最新状态（保留历史事件）并同步清空运行中 worker 的该传感器上下文。"""
        if self._repo is None:
            return {"ok": False, "deleted": False, "runtime_reset": 0}
        deleted = bool(self._repo.delete_sensor_state(space_id, sensor_id))
        runtime_reset = 0
        workers = self.evaluator._workers()
        for worker in workers.values():
            runtimes = getattr(worker, "runtimes", None)
            if not isinstance(runtimes, dict):
                continue
            camera = getattr(worker, "camera", None)
            if camera is not None and str(getattr(camera, "space_id", "") or "") != space_id:
                continue
            for rt in runtimes.values():
                if str(getattr(rt, "sensor_id", "") or "") == sensor_id:
                    clear_runtime_sensor(rt)
                    runtime_reset += 1
        return {"ok": True, "deleted": deleted, "runtime_reset": runtime_reset}

    # ------------------------------------------------------------- 可观测
    def stats(self) -> dict[str, Any]:
        """运行态快照（/api/health 的 sensors 段）。"""
        base = sensor_health(self.db)
        with self._lock:
            counters = {
                "ingested": self._ingested, "stale": self._stale,
                "emitted": self._emitted, "fusion_forced": self._fusion_forced,
                "last_error": self._last_error, "last_ingest_ts": self._last_ingest_ts,
            }
        mqtt_stats = getattr(self._mqtt, "stats", None)
        mqtt = mqtt_stats() if callable(mqtt_stats) else {}
        return {
            **base,
            "enabled": self.fusion_enabled,
            "fusion_enabled": self.fusion_enabled,
            "repository_error": self.repository_error,
            **counters,
            "mqtt": mqtt,
        }
