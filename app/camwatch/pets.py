"""宠物丢失跨摄像头状态机（M4）。

边界（已确认）：
  - 先按「空间 + 物种」归组：同一空间内任一路摄像头看到该物种即刷新最后见到时间；
    个体区分通过可选 re-ID 解析器（entry_points 组 ``camwatch.pet_reid``）返回的
    identity 与 ``PetProfile.reid_key`` 匹配，未启用插件时退回物种级；
  - 状态持久化在可选仓储能力 ``PetRepository``（内置 SQLite schema v4 的
    pets / pet_states / pet_events 表），**不并入** ``Storage`` 必选协议；存储未实现时
    服务降级为 ``available=False``，其余功能不受影响；
  - 观测来源：EventBus 的 ``incident`` 事件（pet_appear 等宠物规则，优先读 worker
    记录的命中类 ``gates.hit_classes``）与手动/外部观测接口；
  - 状态机：unknown → home（首次看到）；home → lost（空间内超过阈值无观测，
    派发 ``pet_lost``）；lost → home（再次看到，派发 ``pet_returned``）。
    每次转换同步写入 pet_events 并经 EventBus 派发同名事件（第三方可订阅）。

事件载荷（dict，同时落库 PetEvent）字段：``event``（pet_lost / pet_returned）、
``event_id``、``pet_id``、``pet_name``、``species``、``space_id``、``state``、
``camera_id``、``last_seen_ts``、``last_seen_camera_id``、``lost_since_ts``、
``lost_after_s``、``ts``。
"""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from .contracts import PetIdentityResolver, PetObservationView
from .models import (
    PET_EVENT_LOST,
    PET_EVENT_RETURNED,
    PET_STATE_HOME,
    PET_STATE_LOST,
    PetEvent,
    PetObservation,
    PetProfile,
    PetState,
    now_iso,
)
from .registry import CONTRACT_VERSION, check_contract, contract_of, entry_point_allowed
from .storage import Storage
from .timeutil import epoch_to_local_iso, iso_to_epoch

__all__ = [
    "PetPresenceService", "SpeciesOnlyResolver", "PetIdentityResolver",
    "PetObservationView", "PET_EVENT_LOST", "PET_EVENT_RETURNED",
    "PET_REID_ENTRY_POINT_GROUP", "PET_OBSERVER_PRIORITY",
    "load_pet_reid",
]

logger = logging.getLogger(__name__)

PET_REID_ENTRY_POINT_GROUP = "camwatch.pet_reid"
PET_OBSERVER_PRIORITY = 50  # 在通知策略(100)之后、第三方默认订阅者(0)之前处理
_PET_REPO_METHODS = (
    "list_pets", "get_pet", "save_pet", "delete_pet",
    "list_pet_states", "get_pet_state", "save_pet_state", "delete_pet_state",
    "add_pet_event", "list_pet_events", "delete_pet_events",
)


# --------------------------------------------------------------------------- re-ID 扩展点
class SpeciesOnlyResolver:
    """内置默认 re-ID：不做个体识别，仅沿用观测自带的 identity（空=按空间+物种归组）。"""

    camwatch_contract = CONTRACT_VERSION
    builtin = True

    def resolve(self, observation: PetObservationView) -> str | None:
        ident = str(getattr(observation, "identity", "") or "").strip().lower()
        return ident or None


class _FunctionResolver:
    """把函数式入口适配成带 ``resolve()`` 的解析器对象。"""

    def __init__(self, fn: Callable[[Any], Any]) -> None:
        self._fn = fn

    def resolve(self, observation: Any) -> Any:
        return self._fn(observation)


def _declared_contract(loaded: Any, resolver: Any) -> str | None:
    """按 插件对象 → 包装后的解析器 → 模块 顺序读取 camwatch_contract 声明。"""
    for obj in (loaded, resolver):
        declared = contract_of(obj)
        if declared is not None:
            return declared
    module = sys.modules.get(str(getattr(resolver, "__module__", "") or ""))
    if module is None:
        module = inspect.getmodule(getattr(resolver, "resolve", None))
    return contract_of(module) if module is not None else None


def _as_resolver(obj: Any) -> Any | None:
    """把入口值转成带 ``resolve(observation)`` 的对象；不支持时返回 None。"""
    if isinstance(obj, type):
        try:
            obj = obj()
        except Exception:  # noqa: BLE001 - 无参构造失败按不支持处理
            return None
    if callable(getattr(obj, "resolve", None)):
        return obj
    if callable(obj):
        return _FunctionResolver(obj)
    return None


def _resolver_info(*, name: str, builtin: bool, contract: str | None,
                   module: str = "", error: str = "") -> dict[str, Any]:
    return {
        "name": name, "builtin": builtin, "contract": contract or "undeclared",
        "module": module or __name__, "error": error,
    }


def load_pet_reid(impl: str) -> tuple[Any, dict[str, Any]]:
    """按配置加载个体 re-ID 解析器；失败一律回退内置物种级并记录原因（不阻断启动）。

    入口名遵循插件白名单（白名单项写 ``pet_reid.<name>`` / ``pet_reid.*`` / ``*``）；
    入口值可为带 ``resolve(observation)`` 的对象、同签名可调用函数或零参类。
    """
    name = (impl or "").strip().lower()
    if not name:
        return SpeciesOnlyResolver(), _resolver_info(
            name="", builtin=True, contract=CONTRACT_VERSION
        )
    info = _resolver_info(name=name, builtin=False, contract=None)
    target = f"pet_reid.{name}"
    if not entry_point_allowed(target):
        info["error"] = f"入口 {target} 被白名单 CAMWATCH_PLUGIN_ALLOWLIST 排除"
        return SpeciesOnlyResolver(), info
    try:
        eps = list(importlib.metadata.entry_points(group=PET_REID_ENTRY_POINT_GROUP))
    except Exception as exc:  # noqa: BLE001 - 元数据损坏按未安装处理
        info["error"] = f"读取 entry_points 失败: {exc}"
        return SpeciesOnlyResolver(), info
    ep = next(
        (e for e in eps if str(getattr(e, "name", "") or "").strip().lower() == name),
        None,
    )
    if ep is None:
        info["error"] = (
            f"未找到 pet_reid 入口 {name!r}（entry_points 组 {PET_REID_ENTRY_POINT_GROUP}）"
        )
        return SpeciesOnlyResolver(), info
    try:
        loaded = ep.load()
    except Exception as exc:  # noqa: BLE001 - 单个插件加载失败不影响宿主
        info["error"] = f"加载失败: {exc}"
        return SpeciesOnlyResolver(), info
    resolver = _as_resolver(loaded)
    if resolver is None:
        info["error"] = (
            "入口值须为带 resolve(observation) 的对象或同签名函数，"
            f"实际为 {type(loaded).__name__}"
        )
        return SpeciesOnlyResolver(), info
    declared = _declared_contract(loaded, resolver)
    ok, reason = check_contract(declared)
    info.update(contract=declared or "undeclared", module=str(getattr(resolver, "__module__", "") or ""))
    if not ok:
        info["error"] = f"契约不兼容: {reason}"
        return SpeciesOnlyResolver(), info
    if declared is None:
        logger.warning(
            "宠物 re-ID 插件 %s 未声明 camwatch_contract（1.x 期间按兼容处理，2.0 起拒绝）",
            name,
        )
    return resolver, info


# --------------------------------------------------------------------------- 辅助
def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _species_text(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text[:32] if text else ""


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _collect_hit_classes(evidence: dict[str, Any]) -> list[str]:
    """收集事件证据里的关联物命中类（worker 写入 gates.hit_classes，兼容顶层键）。"""
    out: list[str] = []
    for key in ("hit_classes", "classes"):
        out.extend(_string_list(evidence.get(key)))
    gates = evidence.get("gates")
    if isinstance(gates, dict):
        out.extend(_string_list(gates.get("hit_classes")))
    seen: list[str] = []
    for item in out:
        low = item.lower()
        if low and low not in seen:
            seen.append(low)
    return seen


_SPECIES_TEXT_PATTERNS = {
    "cat": (re.compile(r"\b(?:cat|kitten)s?\b", re.IGNORECASE), ("猫",)),
    "dog": (re.compile(r"\b(?:dog|puppy|pup)s?\b", re.IGNORECASE), ("狗", "犬")),
}


def _species_from_text(text: str) -> set[str]:
    """从 VLM 结论/标题文本提取候选物种（仅猫/狗；无法判断时返回空集）。"""
    found: set[str] = set()
    if not text:
        return found
    for species, (pattern, zh_words) in _SPECIES_TEXT_PATTERNS.items():
        if pattern.search(text) or any(word in text for word in zh_words):
            found.add(species)
    return found


def _incident_text(incident: Any, evidence: dict[str, Any]) -> str:
    """汇总事件自身与 VLM 结论文本，用于动物种属消歧（门控类名可能误分类）。"""
    parts = [_field(incident, "title", ""), _field(incident, "detail", "")]
    verdict = evidence.get("verdict")
    if isinstance(verdict, Mapping):
        parts.extend([verdict.get("reason", ""), verdict.get("description", "")])
    elif isinstance(verdict, str):
        parts.append(verdict)
    return " ".join(str(part) for part in parts if part)


def _identity_from_evidence(evidence: dict[str, Any]) -> str:
    """事件证据里自带的个体身份（插件可在 evidence 写 pet_identity / identity / reid_key）。"""
    sources: list[dict[str, Any]] = [evidence]
    gates = evidence.get("gates")
    if isinstance(gates, dict):
        sources.append(gates)
    for src in sources:
        for key in ("pet_identity", "identity", "reid_key"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()[:64]
    return ""


def _has_pet_repository(db: Any) -> bool:
    return db is not None and all(callable(getattr(db, name, None)) for name in _PET_REPO_METHODS)


_PET_TRIGGER_SPECIES = frozenset({"cat", "dog"})


def _is_pet_rule(rule: Any) -> bool:
    """判断规则是否会产生宠物观测（预置 pet_appear 或触发类含猫/狗）。"""
    if str(getattr(rule, "id", "") or "") == "pet_appear":
        return True
    classes = {
        _species_text(c) for c in (getattr(rule, "trigger_classes", None) or [])
    }
    return bool(classes & _PET_TRIGGER_SPECIES)


# --------------------------------------------------------------------------- 服务
class PetPresenceService:
    """跨摄像头宠物存在状态机：订阅 incident 事件 + 后台评估 + 状态持久化。"""

    def __init__(
        self,
        settings: Any,
        db: Storage,
        event_bus: Any | None = None,
        *,
        resolver: Any | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._repo: Any = db if _has_pet_repository(db) else None
        self.repository_error = (
            "" if self._repo is not None
            else "当前存储实现未提供 PetRepository 可选能力（宠物状态机不可持久化）"
        )
        if resolver is not None:
            self._resolver: Any = resolver
            self.resolver_info = _resolver_info(
                name="custom", builtin=False, contract=contract_of(resolver) or CONTRACT_VERSION
            )
        else:
            self._resolver, self.resolver_info = load_pet_reid(
                str(getattr(settings, "pet_reid_impl", "") or "")
            )
        self._unsubscribe: Callable[[], None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._emitted: dict[str, int] = {PET_EVENT_LOST: 0, PET_EVENT_RETURNED: 0}
        self._observations = 0
        self._resolver_errors = 0
        self._last_error = ""
        self._last_eval_ts = ""

    # ------------------------------------------------------------- 生命周期
    @property
    def available(self) -> bool:
        return self._repo is not None

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "pet_monitor_enabled", True))

    def start(self) -> None:
        """订阅 incident 事件并启动后台评估线程（幂等；未启用或仓储缺失时跳过）。"""
        if not self.available or not self.enabled:
            return
        if self.event_bus is not None and self._unsubscribe is None:
            try:
                from .events import INCIDENT_EVENT

                self._unsubscribe = self.event_bus.subscribe(
                    INCIDENT_EVENT, self.on_incident, priority=PET_OBSERVER_PRIORITY
                )
            except Exception as exc:  # noqa: BLE001 - 总线异常不应阻断启动
                self._record_error(f"订阅 incident 事件失败: {exc}")
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="camwatch-pets", daemon=True
            )
            self._thread.start()

    def close(self) -> None:
        """停止后台线程并取消事件订阅（幂等；由 AppState.shutdown 调用）。"""
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        unsub, self._unsubscribe = self._unsubscribe, None
        if unsub is not None:
            try:
                unsub()
            except Exception:  # noqa: BLE001 - 关闭阶段取消订阅失败不阻断清理
                pass

    def _loop(self) -> None:
        interval = max(0.05, float(getattr(self.settings, "pet_eval_interval_s", 30.0)))
        while not self._stop.wait(interval):
            try:
                self.evaluate()
            except Exception as exc:  # noqa: BLE001 - 后台线程不能因单次评估失败退出
                self._record_error(f"后台评估失败: {exc}")
                logger.warning("宠物状态后台评估失败: %s", exc, exc_info=True)

    def _record_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message[:300]

    # ------------------------------------------------------------- 仓储薄封装
    def list_pets(self, space_id: str | None = None) -> list[PetProfile]:
        if self._repo is None:
            return []
        return list(self._repo.list_pets(space_id))

    def get_pet(self, pet_id: str) -> PetProfile | None:
        if self._repo is None:
            return None
        return self._repo.get_pet(pet_id)

    def save_pet(self, pet: PetProfile) -> PetProfile:
        if self._repo is None:
            raise RuntimeError(self.repository_error)
        return self._repo.save_pet(pet) or pet

    def delete_pet(self, pet_id: str) -> bool:
        if self._repo is None:
            return False
        return bool(self._repo.delete_pet(pet_id))

    def list_events(
        self, *, pet_id: str | None = None, space_id: str | None = None, limit: int = 100
    ) -> list[PetEvent]:
        if self._repo is None:
            return []
        return list(
            self._repo.list_pet_events(pet_id=pet_id, space_id=space_id, limit=limit)
        )

    def reset(self, pet_id: str) -> bool:
        """把宠物状态重置为 unknown（清空最后见到/丢失时刻，保留历史事件）。"""
        if self._repo is None:
            return False
        with self._lock:
            if self._repo.get_pet(pet_id) is None:
                return False
            self._repo.delete_pet_state(pet_id)
            return True

    # ------------------------------------------------------------- incident 观测
    def on_incident(self, incident: Any) -> None:
        """EventBus ``incident`` 订阅处理器：从宠物相关事件派生观测并推进状态机。"""
        try:
            obs = self._observation_from_incident(incident)
            if obs is not None:
                self.observe(obs)
        except Exception as exc:  # noqa: BLE001 - 订阅处理器不得影响落库与其它订阅者
            self._record_error(f"处理 incident 失败: {exc}")
            logger.warning("宠物状态机处理事件失败: %s", exc, exc_info=True)

    def _observation_from_incident(self, incident: Any) -> PetObservation | None:
        if self._repo is None:
            return None
        incident_type = str(_field(incident, "incident_type", "") or "")
        if not incident_type or incident_type.endswith(("_recovered", "_candidate")):
            return None
        camera_id = str(_field(incident, "camera_id", "") or "")
        space_id = str(_field(incident, "space_id", "") or "")
        camera = self.db.get_camera(camera_id) if camera_id else None
        if camera is not None and not space_id:
            space_id = str(camera.space_id or "")
        if not space_id:
            return None
        rule_id = str(_field(incident, "rule_id", "") or "")
        rule = self.db.get_rule(rule_id) if rule_id else None
        evidence = _field(incident, "evidence", None)
        evidence = evidence if isinstance(evidence, dict) else {}
        species = self._incident_species(
            space_id, incident_type, evidence, rule, incident=incident
        )
        if not species:
            return None
        ts = str(_field(incident, "event_ts", "") or _field(incident, "ts", "") or "")
        return PetObservation(
            space_id=space_id,
            camera_id=camera_id,
            species=species,
            identity=_identity_from_evidence(evidence),
            ts=ts or now_iso(),
            incident_id=str(_field(incident, "id", "") or ""),
            rule_id=rule_id,
        )

    def _incident_species(
        self, space_id: str, incident_type: str, evidence: dict[str, Any], rule: Any,
        *, incident: Any = None,
    ) -> str:
        """确定事件对应的物种：显式字段 → VLM 文案消歧 → 命中类 → 规则触发类兜底。

        局部检测器的物种类名可能把猫误判成狗（或反之），所以宠物事件不能只凭
        ``hit_classes`` 直接判定：VLM 结论/标题明确提到物种时优先按文案归属；
        命中类与档案不匹配时再回退到规则触发类，避免已确认的宠物出现被直接丢弃。
        """
        profile_species = {p.species for p in self.list_pets(space_id) if p.enabled}
        explicit = _species_text(evidence.get("species") or evidence.get("pet_species"))
        if explicit:
            return explicit
        candidates = _collect_hit_classes(evidence)
        rule_classes = [
            _species_text(c) for c in (getattr(rule, "trigger_classes", None) or [])
        ]
        pet_event = incident_type == "pet_appear" or bool(
            set(rule_classes) & {"cat", "dog"}
        )
        if pet_event:
            hints = _species_from_text(_incident_text(incident, evidence))
            if hints:
                matched_hints = sorted(hints & profile_species)
                if len(matched_hints) == 1:
                    return matched_hints[0]
                if not matched_hints:
                    return ""  # VLM 明确是某种宠物但空间无该物种档案，不能误记到其它物种
                # 文案同时提到多个物种：仅在命中类能唯一落到档案物种时采用
                for cand in candidates:
                    if cand in profile_species:
                        return cand
                return ""
        if candidates:
            for cand in candidates:
                if cand in profile_species:
                    return cand
            if not pet_event:
                return ""  # 命中的是非宠物类或无对应档案，不能误记到其它物种
        matches = sorted({c for c in rule_classes if c and c in profile_species})
        if len(matches) == 1:
            return matches[0]
        if not matches and incident_type == "pet_appear":
            fallback = sorted(c for c in ("cat", "dog") if c in profile_species)
            if len(fallback) == 1:
                return fallback[0]
        return ""

    # ------------------------------------------------------------- 观测与状态机
    def observe(self, observation: PetObservation) -> list[dict[str, Any]]:
        """记录一条观测：匹配档案、刷新最后见到；lost→home 时派发 pet_returned。

        返回本次新产生的状态事件载荷列表（无转换时为空列表）。
        """
        if self._repo is None:
            return []
        emitted: list[dict[str, Any]] = []
        with self._lock:
            identity = self._resolve_identity(observation)
            space_id = self._observation_space(observation)
            if not space_id:
                return []
            ts_epoch = iso_to_epoch(observation.ts)
            ts = observation.ts if ts_epoch is not None else now_iso()
            ts_epoch = ts_epoch if ts_epoch is not None else self._clock()
            profiles = self._matching_profiles(space_id, observation.species, identity)
            for profile in profiles:
                payload = self._apply_observation(
                    profile, observation, ts, ts_epoch, identity
                )
                if payload is not None:
                    emitted.append(payload)
        self._emit_many(emitted)
        return emitted

    def _resolve_identity(self, observation: PetObservation) -> str:
        with self._lock:
            self._observations += 1
        identity = ""
        try:
            resolved = self._resolver.resolve(observation)
            if isinstance(resolved, str):
                identity = resolved.strip().lower()[:64]
        except Exception as exc:  # noqa: BLE001 - 插件解析失败退回物种级，不影响主链路
            with self._lock:
                self._resolver_errors += 1
            self._record_error(f"re-ID 解析失败: {exc}")
            logger.warning("宠物 re-ID 解析失败，退回物种级: %s", exc)
        if identity:
            return identity
        return str(observation.identity or "").strip().lower()[:64]

    def _observation_space(self, observation: PetObservation) -> str:
        if observation.space_id:
            return observation.space_id
        if observation.camera_id:
            cam = self.db.get_camera(observation.camera_id)
            if cam is not None:
                return str(cam.space_id or "")
        return ""

    def _matching_profiles(
        self, space_id: str, species: str, identity: str
    ) -> list[PetProfile]:
        profiles = [
            p for p in self.list_pets(space_id)
            if p.enabled and p.species == species
        ]
        if identity:
            keyed = [p for p in profiles if (p.reid_key or "").strip().lower() == identity]
            if keyed:
                return keyed
        # 无个体身份（或身份未登记）：只更新未设 reid_key 的物种级档案，避免误归到具体个体
        return [p for p in profiles if not (p.reid_key or "").strip()]

    def _apply_observation(
        self,
        profile: PetProfile,
        observation: PetObservation,
        ts: str,
        ts_epoch: float,
        identity: str,
    ) -> dict[str, Any] | None:
        state = self._repo.get_pet_state(profile.id) or PetState(
            pet_id=profile.id, space_id=profile.space_id
        )
        previous = state.state
        last_epoch = iso_to_epoch(state.last_seen_ts)
        if last_epoch is not None and ts_epoch < last_epoch:
            return None  # 迟到的旧观测不回退最后见到时间，也不触发“回家”
        previous_lost_since = state.lost_since_ts
        state.space_id = profile.space_id
        state.state = PET_STATE_HOME
        state.last_seen_ts = ts
        state.last_seen_camera_id = observation.camera_id
        state.last_seen_incident_id = observation.incident_id
        if identity:
            state.last_seen_identity = identity
        state.lost_since_ts = ""
        state.updated_at = now_iso()
        self._repo.save_pet_state(state)
        if previous != PET_STATE_LOST:
            return None
        detail = {
            "previous_state": previous,
            "lost_since_ts": previous_lost_since,
            "identity": identity,
            "incident_id": observation.incident_id,
            "rule_id": observation.rule_id,
            "seen_ts": ts,
        }
        return self._record_transition(
            profile, state, PET_EVENT_RETURNED,
            camera_id=observation.camera_id, detail=detail,
        )

    def evaluate(self, now: float | None = None) -> list[dict[str, Any]]:
        """评估所有在家宠物：空间内超过阈值无观测的转为丢失并派发 pet_lost。"""
        if self._repo is None:
            return []
        emitted: list[dict[str, Any]] = []
        with self._lock:
            now_epoch = float(now) if now is not None else float(self._clock())
            now_text = epoch_to_local_iso(now_epoch) or now_iso()
            states = {s.pet_id: s for s in self._repo.list_pet_states(None)}
            for profile in self.list_pets():
                payload = self._evaluate_profile(profile, states.get(profile.id), now_epoch, now_text)
                if payload is not None:
                    emitted.append(payload)
            self._last_eval_ts = now_text
        self._emit_many(emitted)
        return emitted

    def cooldown_warnings(
        self, space_id: str, threshold_s: float,
        *, cameras: list[Any] | None = None, rules: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """列出空间内生效宠物规则的摄像头冷却 >= 丢失阈值的冲突（仅提示，不阻断）。

        冷却期间该摄像头不会产生新的宠物观测；阈值不大于冷却时，单路覆盖会在
        冷却结束前判定丢失并周期性误报（同空间其他摄像头可独立刷新，故不强制限制）。
        """
        if not space_id or self._repo is None:
            return []
        threshold = float(threshold_s)
        if rules is None:
            rules = {
                r.id: r for r in self.db.list_rules()
                if getattr(r, "enabled", True) and _is_pet_rule(r)
            }
        if cameras is None:
            cameras = list(self.db.list_cameras())
        warnings: list[dict[str, Any]] = []
        for cam in cameras:
            if str(getattr(cam, "space_id", "") or "") != space_id:
                continue
            if not bool(getattr(cam, "enabled", True)):
                continue
            for binding in (getattr(cam, "rules", None) or []):
                if not bool(getattr(binding, "enabled", True)):
                    continue
                rule = rules.get(str(getattr(binding, "rule_id", "") or ""))
                if rule is None or not bool(getattr(rule, "enabled", True)):
                    continue
                cooldown = float(getattr(rule, "cooldown_s", 0.0) or 0.0)
                if cooldown <= 0 or threshold > cooldown:
                    continue
                cam_name = str(getattr(cam, "name", "") or "")
                rule_name = str(getattr(rule, "name", "") or getattr(rule, "id", ""))
                warnings.append({
                    "camera_id": str(getattr(cam, "id", "") or ""),
                    "camera_name": cam_name,
                    "rule_id": str(getattr(rule, "id", "") or ""),
                    "rule_name": rule_name,
                    "cooldown_s": cooldown,
                    "threshold_s": threshold,
                    "message": (
                        f"摄像头「{cam_name}」的「{rule_name}」冷却 {cooldown:g}s "
                        f"≥ 丢失阈值 {threshold:g}s；单路覆盖时可能误判丢失"
                        "（同空间多路摄像头可互补）"
                    ),
                })
        return warnings

    def _lost_threshold(self, profile: PetProfile) -> float:
        if profile.lost_after_s is not None:
            return float(profile.lost_after_s)
        return float(getattr(self.settings, "pet_lost_after_s", 1800.0))

    def _evaluate_profile(
        self, profile: PetProfile, state: PetState | None,
        now_epoch: float, now_text: str,
    ) -> dict[str, Any] | None:
        if not profile.enabled or state is None or state.state != PET_STATE_HOME:
            return None
        last_epoch = iso_to_epoch(state.last_seen_ts)
        if last_epoch is None:
            return None
        threshold = self._lost_threshold(profile)
        elapsed = now_epoch - last_epoch
        if elapsed + 1e-9 < threshold:
            return None
        previous_lost_since = state.lost_since_ts
        state.space_id = profile.space_id
        state.state = PET_STATE_LOST
        state.lost_since_ts = now_text
        state.updated_at = now_iso()
        self._repo.save_pet_state(state)
        detail = {
            "previous_state": PET_STATE_HOME,
            "previous_lost_since_ts": previous_lost_since,
            "elapsed_s": round(max(0.0, elapsed), 3),
            "identity": state.last_seen_identity,
            "incident_id": state.last_seen_incident_id,
            "lost_after_s": threshold,
        }
        return self._record_transition(
            profile, state, PET_EVENT_LOST,
            camera_id=state.last_seen_camera_id, detail=detail,
        )

    # ------------------------------------------------------------- 事件落库/派发
    def _record_transition(
        self, profile: PetProfile, state: PetState, event_type: str, *,
        camera_id: str, detail: dict[str, Any],
    ) -> dict[str, Any]:
        event = PetEvent(
            pet_id=profile.id,
            space_id=profile.space_id,
            event_type=event_type,
            camera_id=camera_id,
            state=state.state,
            last_seen_ts=state.last_seen_ts,
            lost_after_s=self._lost_threshold(profile),
            detail=detail,
        )
        saved = self._repo.add_pet_event(event) or event
        self._emitted[event_type] = self._emitted.get(event_type, 0) + 1
        return {
            "event": event_type,
            "event_id": saved.id,
            "pet_id": profile.id,
            "pet_name": profile.name,
            "species": profile.species,
            "space_id": profile.space_id,
            "state": state.state,
            "camera_id": camera_id,
            "last_seen_ts": state.last_seen_ts,
            "last_seen_camera_id": state.last_seen_camera_id,
            "lost_since_ts": state.lost_since_ts,
            "lost_after_s": float(event.lost_after_s),
            "ts": saved.ts,
        }

    def _emit_many(self, payloads: list[dict[str, Any]]) -> None:
        if self.event_bus is None:
            return
        for payload in payloads:
            event_name = str(payload.get("event", ""))
            if not event_name:
                continue
            try:
                self.event_bus.emit(event_name, payload)
            except Exception as exc:  # noqa: BLE001 - 总线关闭/订阅者异常不影响状态机
                self._record_error(f"派发 {event_name} 失败: {exc}")
                logger.warning("派发宠物事件 %s 失败: %s", event_name, exc)

    # ------------------------------------------------------------- 查询/可观测
    def status(self, space_id: str | None = None) -> list[dict[str, Any]]:
        """档案 + 当前状态合并视图（供 /api/pets/status 与前端展示）。"""
        if self._repo is None:
            return []
        now_epoch = float(self._clock())
        states = {s.pet_id: s for s in self._repo.list_pet_states(space_id)}
        camera_list = list(self.db.list_cameras())
        cameras = {c.id: c for c in camera_list}
        pet_rules = {
            r.id: r for r in self.db.list_rules()
            if getattr(r, "enabled", True) and _is_pet_rule(r)
        }
        rows: list[dict[str, Any]] = []
        for profile in self.list_pets(space_id):
            rows.append(self._status_row(
                profile, states.get(profile.id), cameras, now_epoch,
                camera_list=camera_list, pet_rules=pet_rules,
            ))
        return rows

    def _status_row(
        self, profile: PetProfile, state: PetState | None,
        cameras: dict[str, Any], now_epoch: float,
        *, camera_list: list[Any] | None = None,
        pet_rules: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = profile.model_dump(mode="json")
        current = state or PetState(pet_id=profile.id, space_id=profile.space_id)
        camera = cameras.get(current.last_seen_camera_id) if current.last_seen_camera_id else None
        last_epoch = iso_to_epoch(current.last_seen_ts)
        threshold = self._lost_threshold(profile)
        row.update({
            "state": current.state,
            "last_seen_ts": current.last_seen_ts,
            "last_seen_camera_id": current.last_seen_camera_id,
            "last_seen_camera_name": str(getattr(camera, "name", "") or ""),
            "last_seen_incident_id": current.last_seen_incident_id,
            "last_seen_identity": current.last_seen_identity,
            "lost_since_ts": current.lost_since_ts,
            "effective_lost_after_s": threshold,
            "elapsed_s": (
                round(max(0.0, now_epoch - last_epoch), 1) if last_epoch is not None else None
            ),
            "cooldown_warnings": self.cooldown_warnings(
                profile.space_id, threshold, cameras=camera_list, rules=pet_rules
            ),
        })
        return row

    def stats(self) -> dict[str, Any]:
        """运行态快照（/api/health 的 pets 段）：可用性、解析器、订阅/线程与计数。"""
        thread = self._thread
        return {
            "available": self.available,
            "enabled": self.enabled,
            "monitor_running": bool(thread is not None and thread.is_alive()),
            "subscribed": self._unsubscribe is not None,
            "resolver": dict(self.resolver_info),
            "lost_after_s": float(getattr(self.settings, "pet_lost_after_s", 0.0)),
            "eval_interval_s": float(getattr(self.settings, "pet_eval_interval_s", 0.0)),
            "observations": self._observations,
            "emitted": dict(self._emitted),
            "resolver_errors": self._resolver_errors,
            "last_eval_ts": self._last_eval_ts,
            "repository_error": self.repository_error,
            "last_error": self._last_error,
        }
