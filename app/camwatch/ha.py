"""Home Assistant 原生集成（M7）：MQTT Discovery 发布器与 HA 服务通知通道。

边界（不新增必选存储能力与依赖）：
  - A. MQTT Discovery（``HaDiscoveryService``，默认关 ``CAMWATCH_HA_DISCOVERY_ENABLED=0``）：
    复用 ``CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`` 连接 broker，向
    ``<CAMWATCH_HA_DISCOVERY_PREFIX>/<component>/<node_id>/<object_id>/config`` 发布
    retained 配置与 LWT 可用性，让 HA 自动发现设备/实体：
      * 每个（空间, sensor_id）最新状态 → ``binary_sensor``（水浸 moisture / 门窗 window），
        状态 ON/OFF 与属性（kind/state/zone_id/source/ts）分开发布并 retained；
      * 整机一条 ``event`` 实体（HA 2024.8+）：事件落库后发布 ``{"event_type": ...}``，
        ``event_types`` 由规则 id 派生，新事件类型/新传感器首次出现时自动补发配置；
      * 订阅事件总线 ``sensor`` 与 ``incident`` 实时推送；``refresh()`` 重新对齐全部配置与
        状态，并以空 retained 清理已删除传感器/实体遗留的配置与状态主题；
  - B. HA 服务通知（``HaNotifier``，经内置 notifier 实现名 ``ha`` 选用）：
    ``CAMWATCH_NOTIFIER_IMPL=ha`` 或 ``CAMWATCH_NOTIFIER_IMPLS=mqtt,ha``；调用
    ``POST <CAMWATCH_HA_URL>/api/services/<domain>/<service>``（默认 persistent_notification.create），
    带 ``CAMWATCH_HA_TOKEN`` 长期令牌；经现有 ``CompositeNotifier`` / ``PolicyNotifier``
    复用静默、去重、摘要策略；URL/TOKEN 未配置时构建阶段降级为 ``NoopNotifier``；
    任何 HTTP/网络失败只计数告警返回 False，不抛异常、不影响其它通道与落库。
  - 可观测：``/api/health`` 的 ``home_assistant`` 段为
    ``{"discovery": {...}, "notify": {...}}``；令牌值永不出现在统计/日志中。
  - 可选仓储能力缺失（无 ``SensorRepository``）时仍可发布事件实体，仅跳过传感器实体。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Mapping
from typing import Any

from . import __version__
from .contracts import IncidentView, Notifier
from .events import INCIDENT_EVENT
from .models import SENSOR_EVENT, now_iso
from .notify import NoopNotifier
from .sensors import has_sensor_repository

__all__ = [
    "HA_AVAILABILITY_ONLINE", "HA_AVAILABILITY_OFFLINE", "DEFAULT_HA_NOTIFY_SERVICE",
    "topic_token", "entity_object_id", "availability_topic", "sensor_state_topics",
    "incident_state_topic", "sensor_discovery_topic", "event_discovery_topic",
    "ha_device", "build_sensor_discovery", "build_event_discovery",
    "sensor_state_payloads", "incident_event_payload", "format_notify_payload",
    "split_service_name", "HaNotifier", "build_ha_notifier",
    "find_ha_notifier", "ha_notifier_stats", "ha_discovery_stats",
    "HaDiscoveryService",
]

logger = logging.getLogger(__name__)

HA_AVAILABILITY_ONLINE = "online"
HA_AVAILABILITY_OFFLINE = "offline"
DEFAULT_HA_NOTIFY_SERVICE = "persistent_notification.create"

_DISCOVERY_SAFE = re.compile(r"[^a-z0-9_-]+")
_OBJECT_SAFE = re.compile(r"[^a-z0-9_]+")
_KIND_LABEL = {"water_leak": "漏水", "window": "门窗"}
_DEVICE_CLASS = {"water_leak": "moisture", "window": "window"}


# --------------------------------------------------------------------------- 命名与载荷
def topic_token(value: Any) -> str:
    """MQTT 主题段/节点 id 归一化：小写字母数字与 -/_，其余转下划线。"""
    text = _DISCOVERY_SAFE.sub("_", str(value or "").strip().lower()).strip("_-")
    return text or "unknown"


def entity_object_id(node_id: str, *parts: str) -> str:
    """HA discovery 的 object_id / unique_id（小写字母数字与下划线）。"""
    raw = "_".join([str(node_id or "camwatch"), *[str(part or "") for part in parts]])
    text = _OBJECT_SAFE.sub("_", raw.strip().lower()).strip("_")
    return text or "camwatch"


def _state_root(node_id: str) -> str:
    return f"camwatch/ha/{topic_token(node_id)}"


def availability_topic(node_id: str) -> str:
    return f"{_state_root(node_id)}/availability"


def sensor_state_topics(node_id: str, space_id: str, sensor_id: str) -> tuple[str, str]:
    base = f"{_state_root(node_id)}/sensor/{topic_token(space_id)}/{topic_token(sensor_id)}"
    return f"{base}/state", f"{base}/attributes"


def incident_state_topic(node_id: str) -> str:
    return f"{_state_root(node_id)}/incident/state"


def sensor_discovery_topic(
    prefix: str, node_id: str, space_id: str, sensor_id: str
) -> str:
    object_id = entity_object_id(node_id, "sensor", space_id, sensor_id)
    return f"{prefix}/binary_sensor/{topic_token(node_id)}/{object_id}/config"


def event_discovery_topic(prefix: str, node_id: str) -> str:
    object_id = entity_object_id(node_id, "incident")
    return f"{prefix}/event/{topic_token(node_id)}/{object_id}/config"


def ha_device(node_id: str) -> dict[str, Any]:
    """HA 设备注册信息（同 node_id 的实体归入同一设备）。"""
    return {
        "identifiers": [f"camwatch_{topic_token(node_id)}"],
        "name": "camwatch",
        "manufacturer": "camwatch",
        "model": "camwatch",
        "sw_version": __version__,
    }


def _field(item: Any, name: str, default: Any = "") -> Any:
    """同时兼容 SensorState 对象与事件总线 dict 载荷的字段读取。"""
    if isinstance(item, Mapping):
        value = item.get(name, default)
    else:
        value = getattr(item, name, default)
    return default if value is None else value


def build_sensor_discovery(
    prefix: str, node_id: str, state: Any, *, space_name: str = ""
) -> tuple[str, dict[str, Any]]:
    """单个传感器最新状态对应的 binary_sensor discovery 主题与配置。"""
    space_id = str(_field(state, "space_id"))
    sensor_id = str(_field(state, "sensor_id"))
    kind = str(_field(state, "kind") or "water_leak")
    state_topic, attr_topic = sensor_state_topics(node_id, space_id, sensor_id)
    object_id = entity_object_id(node_id, "sensor", space_id, sensor_id)
    label = _KIND_LABEL.get(kind, kind)
    name = f"{space_name.strip()} {label} {sensor_id}".strip() if space_name else f"{label} {sensor_id}"
    config: dict[str, Any] = {
        "name": name.strip(),
        "unique_id": object_id,
        "object_id": object_id,
        "state_topic": state_topic,
        "json_attributes_topic": attr_topic,
        "availability_topic": availability_topic(node_id),
        "payload_available": HA_AVAILABILITY_ONLINE,
        "payload_not_available": HA_AVAILABILITY_OFFLINE,
        "device_class": _DEVICE_CLASS.get(kind, "window"),
        "device": ha_device(node_id),
    }
    return sensor_discovery_topic(prefix, node_id, space_id, sensor_id), config


def build_event_discovery(
    prefix: str, node_id: str, event_types: list[str]
) -> tuple[str, dict[str, Any]]:
    """整机事件实体（HA MQTT event，2024.8+）的 discovery 主题与配置。"""
    object_id = entity_object_id(node_id, "incident")
    config: dict[str, Any] = {
        "name": "camwatch 事件",
        "unique_id": object_id,
        "object_id": object_id,
        "state_topic": incident_state_topic(node_id),
        "event_types": [str(t) for t in event_types if str(t)],
        "availability_topic": availability_topic(node_id),
        "payload_available": HA_AVAILABILITY_ONLINE,
        "payload_not_available": HA_AVAILABILITY_OFFLINE,
        "device": ha_device(node_id),
    }
    return event_discovery_topic(prefix, node_id), config


def sensor_state_payloads(item: Any) -> tuple[str, str]:
    """传感器实体状态载荷（ON/OFF）与 JSON 属性载荷。"""
    active = bool(_field(item, "active", False))
    attributes = {
        "space_id": str(_field(item, "space_id")),
        "sensor_id": str(_field(item, "sensor_id")),
        "kind": str(_field(item, "kind")),
        "state": str(_field(item, "state")),
        "zone_id": str(_field(item, "zone_id")),
        "source": str(_field(item, "source")),
        "active": active,
        "ts": str(_field(item, "ts") or _field(item, "last_ts")),
    }
    return ("ON" if active else "OFF"), json.dumps(attributes, ensure_ascii=False)


def incident_event_payload(incident: Any) -> str:
    """事件实体的状态载荷：HA MQTT event 约定 JSON 含 event_type。"""
    event_type = str(
        _field(incident, "incident_type", "") or _field(incident, "rule_id", "") or "incident"
    )
    return json.dumps({"event_type": event_type}, ensure_ascii=False)


def format_notify_payload(incident: IncidentView | Any) -> dict[str, str]:
    """HA 服务通知的最小跨服务载荷：title + message（兼容 persistent_notification 与 notify.*）。"""
    title = str(_field(incident, "title", "")).strip()
    incident_type = str(
        _field(incident, "incident_type", "") or _field(incident, "rule_id", "") or "incident"
    )
    severity = str(_field(incident, "severity", "") or "-")
    camera_id = str(_field(incident, "camera_id", "") or "-")
    space_id = str(_field(incident, "space_id", "") or "-")
    ts = str(_field(incident, "ts", "") or _field(incident, "event_ts", "") or "")
    detail = str(_field(incident, "detail", "")).strip()[:300]
    lines = [
        f"类型: {incident_type}",
        f"摄像头: {camera_id}（空间: {space_id}）",
        f"级别: {severity}",
    ]
    if ts:
        lines.append(f"时间: {ts}")
    if detail:
        lines.append(f"说明: {detail}")
    return {"title": f"camwatch · {title or incident_type}", "message": "\n".join(lines)}


def split_service_name(service: str) -> tuple[str, str]:
    """把 ``domain.service`` / ``domain/service`` 拆成两段；非法时回退默认服务。"""
    parts = [
        part.strip()
        for part in str(service or "").replace("/", ".").split(".")
        if part.strip()
    ]
    if len(parts) != 2:
        return split_service_name(DEFAULT_HA_NOTIFY_SERVICE)
    return parts[0], parts[1]


# --------------------------------------------------------------------------- B. HA 服务通知
class HaNotifier:
    """Home Assistant 服务通知通道（Notifier 协议实现）。

    直接调用 HA REST API；令牌只保存在实例内，统计与错误信息永不包含令牌值。
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        service: str = DEFAULT_HA_NOTIFY_SERVICE,
        timeout_s: float = 5.0,
        poster: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self._token = str(token or "").strip()
        self.service = str(service or DEFAULT_HA_NOTIFY_SERVICE)
        self.timeout_s = max(0.5, float(timeout_s or 5.0))
        self._poster = poster
        self._lock = threading.Lock()
        self._published = 0
        self._failed = 0
        self._last_error = ""
        self._last_ok_ts = ""

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self._token)

    def service_url(self) -> str:
        domain, name = split_service_name(self.service)
        return f"{self.base_url}/api/services/{domain}/{name}"

    def _record(self, ok: bool, error: str = "") -> None:
        with self._lock:
            if ok:
                self._published += 1
                self._last_ok_ts = now_iso()
            else:
                self._failed += 1
                self._last_error = error[:300]

    def publish(self, incident: IncidentView) -> bool:
        """POST 到 HA 服务；任何异常/非 2xx 都只计数告警并返回 False。"""
        if not self.enabled:
            self._record(False, "HA URL/TOKEN 未配置")
            return False
        url = self.service_url()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        payload = format_notify_payload(incident)
        try:
            if self._poster is not None:
                response = self._poster(url, headers, payload, self.timeout_s)
            else:
                import httpx

                response = httpx.post(url, headers=headers, json=payload, timeout=self.timeout_s)
            status = int(getattr(response, "status_code", 0) or 0)
            if 200 <= status < 300:
                self._record(True)
                return True
            self._record(False, f"HA 服务返回 HTTP {status}")
            logger.warning("HA 服务通知失败: HTTP %s (%s)", status, self.service)
            return False
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响落库/其它通道
            self._record(False, f"HA 通知失败: {exc}")
            logger.warning("HA 服务通知异常: %s", exc)
            return False

    def close(self) -> None:
        pass

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "service": self.service,
                "url_configured": bool(self.base_url),
                "token_configured": bool(self._token),
                "published": self._published,
                "failed": self._failed,
                "last_error": self._last_error,
                "last_ok_ts": self._last_ok_ts,
            }


def build_ha_notifier(settings: Any) -> Notifier:
    """构建 HA 通知通道；URL/TOKEN 任缺时返回 NoopNotifier（不阻断装配）。"""
    url = str(getattr(settings, "ha_url", "") or "").strip()
    token = str(getattr(settings, "ha_token", "") or "").strip()
    service = str(getattr(settings, "ha_notify_service", "") or DEFAULT_HA_NOTIFY_SERVICE)
    if not url or not token:
        logger.warning("HA 服务通知未配置 CAMWATCH_HA_URL/CAMWATCH_HA_TOKEN，通道降级为 Noop")
        return NoopNotifier()
    timeout_s = float(getattr(settings, "ha_notify_timeout_s", 5.0) or 5.0)
    return HaNotifier(url, token, service=service, timeout_s=timeout_s)


def _iter_notifier_chain(root: Any) -> list[Any]:
    """展开通知器包装链（PolicyNotifier/ComponentGuard/CompositeNotifier），防环。"""
    seen: set[int] = set()
    stack: list[Any] = [root]
    ordered: list[Any] = []
    while stack:
        obj = stack.pop()
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        ordered.append(obj)
        members = getattr(obj, "members", None)
        if isinstance(members, (list, tuple)):
            stack.extend(members)
        for attr in ("_inner", "inner"):
            nested = getattr(obj, attr, None)
            if nested is not None and nested is not obj and not callable(nested):
                stack.append(nested)
    return ordered


def find_ha_notifier(notifier: Any) -> HaNotifier | None:
    """在已装配的通知器链中查找 HaNotifier 实例（供健康接口展示运行统计）。"""
    for obj in _iter_notifier_chain(notifier):
        if isinstance(obj, HaNotifier):
            return obj
    return None


def ha_notifier_stats(notifier: Any, settings: Any | None = None) -> dict[str, Any]:
    """HA 通知通道运行态；未装配/未配置时返回禁用默认结构。"""
    found = find_ha_notifier(notifier)
    if found is not None:
        return found.stats()
    return {
        "enabled": False,
        "service": str(getattr(settings, "ha_notify_service", "") or ""),
        "url_configured": bool(getattr(settings, "ha_url", "")),
        "token_configured": bool(getattr(settings, "ha_token", "")),
        "published": 0,
        "failed": 0,
        "last_error": "",
        "last_ok_ts": "",
    }


def ha_discovery_stats(settings: Any) -> dict[str, Any]:
    """Discovery 未装配时的默认运行态（/api/health 的 home_assistant.discovery）。"""
    node_id = topic_token(str(getattr(settings, "ha_node_id", "camwatch") or "camwatch"))
    prefix = (
        str(getattr(settings, "ha_discovery_prefix", "homeassistant") or "")
        .strip().strip("/") or "homeassistant"
    )
    return {
        "enabled": bool(getattr(settings, "ha_discovery_enabled", False)),
        "running": False,
        "connected": False,
        "prefix": prefix,
        "node_id": node_id,
        "availability_topic": availability_topic(node_id),
        "entities": 0,
        "published": 0,
        "errors": 0,
        "last_error": "",
    }


# --------------------------------------------------------------------------- A. Discovery 服务
class HaDiscoveryService:
    """Home Assistant MQTT Discovery 发布服务（可选 MQTT，失败只告警）。"""

    def __init__(
        self,
        settings: Any,
        db: Any,
        event_bus: Any | None = None,
        *,
        notifier: Any = None,
        client: Any | None = None,
        client_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.event_bus = event_bus
        self.notifier = notifier
        self.host = str(getattr(settings, "mqtt_host", "127.0.0.1") or "127.0.0.1")
        self.port = int(getattr(settings, "mqtt_port", 1883) or 1883)
        self.username = str(getattr(settings, "mqtt_username", "") or "")
        self.password = str(getattr(settings, "mqtt_password", "") or "")
        self.prefix = (
            str(getattr(settings, "ha_discovery_prefix", "homeassistant") or "")
            .strip().strip("/") or "homeassistant"
        )
        self.node_id = topic_token(str(getattr(settings, "ha_node_id", "camwatch") or "camwatch"))
        self.client_id = f"{self.node_id}-ha"
        self._client = client
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._running = False
        self._connected = False
        self._unsubs: list[Callable[[], None]] = []
        self._retained: set[str] = set()
        self._event_types: list[str] = []
        self._published = 0
        self._errors = 0
        self._last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "ha_discovery_enabled", False))

    # ------------------------------------------------------------- 生命周期
    def _record_error(self, message: str) -> None:
        with self._lock:
            self._errors += 1
            self._last_error = message[:300]

    def _make_client(self) -> Any:
        try:
            import paho.mqtt.client as mqtt  # 延迟导入
        except ImportError as exc:  # pragma: no cover - 运行环境缺可选依赖
            raise RuntimeError(f"未安装 paho-mqtt，无法启用 HA Discovery: {exc}") from exc
        api_version = getattr(getattr(mqtt, "CallbackAPIVersion", None), "VERSION2", None)
        try:
            if api_version is not None:
                client = mqtt.Client(api_version, client_id=self.client_id, clean_session=True)
            else:
                client = mqtt.Client(client_id=self.client_id, clean_session=True)
        except (AttributeError, TypeError):
            client = mqtt.Client(client_id=self.client_id, clean_session=True)
        if self.username:
            client.username_pw_set(self.username, self.password or None)
        return client

    def _bind(self, client: Any) -> None:
        def on_connect(c: Any, userdata: Any, flags: Any, reason_code: Any, *args: Any) -> None:
            ok = str(reason_code) in ("0", "Success", "Connection accepted")
            self._connected = ok
            if ok:
                self._publish(availability_topic(self.node_id), HA_AVAILABILITY_ONLINE)
                self._publish_snapshot()
            logger.info(
                "HA Discovery 已连接 %s:%d (reason=%s) discovery=%s/%s",
                self.host, self.port, reason_code, self.prefix, self.node_id,
            )

        def on_disconnect(c: Any, userdata: Any, *args: Any) -> None:
            self._connected = False
            logger.warning("HA Discovery MQTT 断开 %s:%d，paho 将自动重连", self.host, self.port)

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect

    def _subscribe_bus(self) -> None:
        bus = self.event_bus
        if bus is None:
            return
        unsubs: list[Callable[[], None]] = []
        try:
            unsubs.append(bus.subscribe(SENSOR_EVENT, self._on_sensor))
            unsubs.append(bus.subscribe(INCIDENT_EVENT, self._on_incident, priority=10))
        except Exception as exc:  # noqa: BLE001 - 订阅失败不阻断 MQTT 发布
            for unsub in unsubs:
                try:
                    unsub()
                except Exception:  # noqa: BLE001
                    pass
            self._record_error(f"订阅事件失败: {exc}")
            logger.warning("HA Discovery 订阅事件失败: %s", exc)
            return
        with self._lock:
            self._unsubs = unsubs

    def _unsubscribe_bus(self) -> None:
        with self._lock:
            unsubs, self._unsubs = self._unsubs, []
        for unsub in unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001 - 退订失败不阻断关闭
                pass

    def start(self) -> None:
        """按配置启动 MQTT Discovery（未启用/已运行跳过；失败只记录并告警）。"""
        if not self.enabled or self._running:
            return
        try:
            client = self._client
            if client is None:
                factory = self._client_factory
                client = factory() if callable(factory) else self._make_client()
                self._client = client
            self._bind(client)
            will_set = getattr(client, "will_set", None)
            if callable(will_set):
                will_set(availability_topic(self.node_id), payload=HA_AVAILABILITY_OFFLINE, qos=1, retain=True)
            client.connect_async(self.host, self.port, 30)
            client.loop_start()
            self._running = True
            self._subscribe_bus()
            logger.info(
                "HA Discovery 已启动: %s:%d prefix=%s node=%s",
                self.host, self.port, self.prefix, self.node_id,
            )
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"HA Discovery 启动失败: {exc}")
            logger.warning("HA Discovery 启动失败（不影响主应用）: %s", exc)

    def close(self) -> None:
        """退订事件总线；曾运行/连接时发离线可用性并停止 paho 循环。"""
        self._unsubscribe_bus()
        was_active = self._running or self._connected
        client, self._client = self._client, None
        self._running = False
        self._connected = False
        if client is not None and was_active:
            try:
                info = client.publish(
                    availability_topic(self.node_id), HA_AVAILABILITY_OFFLINE, qos=1, retain=True
                )
                wait = getattr(info, "wait_for_publish", None)
                if callable(wait):
                    wait(timeout=1.0)
            except Exception:  # noqa: BLE001 - 关闭阶段尽力而为
                pass
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------- 发布基础
    def _publish(self, topic: str, payload: str, *, retain: bool = True) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            info = client.publish(topic, payload, qos=1, retain=retain)
            wait = getattr(info, "wait_for_publish", None)
            if callable(wait):
                wait(timeout=2.0)
            rc = getattr(info, "rc", 0)
            if rc not in (0, None):
                raise RuntimeError(f"publish rc={rc}")
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"HA Discovery 发布失败 ({topic}): {exc}")
            return False
        with self._lock:
            self._published += 1
            if retain:
                self._retained.add(topic)
        return True

    def _sensor_states(self) -> list[Any]:
        if not has_sensor_repository(self.db):
            return []
        try:
            return list(self.db.list_sensor_states())
        except Exception as exc:  # noqa: BLE001 - 读取失败只告警，不阻断事件实体发布
            self._record_error(f"读取传感器状态失败: {exc}")
            return []

    def _space_names(self) -> dict[str, str]:
        try:
            return {str(space.id): str(space.name or "") for space in self.db.list_spaces()}
        except Exception:  # noqa: BLE001
            return {}

    def _collect_event_types(self) -> list[str]:
        types: list[str] = []
        try:
            rules = self.db.list_rules()
        except Exception:  # noqa: BLE001
            rules = []
        for rule in rules:
            rid = str(getattr(rule, "id", "") or "").strip()
            if rid and rid not in types:
                types.append(rid)
        if not types:
            types = ["fall", "stranger", "pet_appear", "window_open", "water_leak"]
        return types

    def _entity_count(self) -> int:
        with self._lock:
            return sum(1 for topic in self._retained if topic.endswith("/config"))

    # ------------------------------------------------------------- 对齐与推送
    def _publish_event_config(self, event_types: list[str]) -> bool:
        types = list(dict.fromkeys(str(t) for t in event_types if str(t)))
        if not types:
            return False
        topic, config = build_event_discovery(self.prefix, self.node_id, types)
        ok = self._publish(topic, json.dumps(config, ensure_ascii=False))
        with self._lock:
            self._event_types = types
        return ok

    def _publish_snapshot(self) -> dict[str, Any]:
        """按当前库内传感器状态与规则全量对齐配置/状态，并清理已删除实体的 retained。"""
        spaces = self._space_names()
        states = self._sensor_states()
        # desired 收集本次应保留的全部主题：节点状态 + 传感器发现/状态/属性 + 事件发现。
        desired: set[str] = {
            availability_topic(self.node_id),
            incident_state_topic(self.node_id),
        }
        published_states = 0
        for state in states:
            space_id = str(_field(state, "space_id"))
            sensor_id = str(_field(state, "sensor_id"))
            topic, config = build_sensor_discovery(
                self.prefix, self.node_id, state, space_name=spaces.get(space_id, "")
            )
            desired.add(topic)
            state_topic, attr_topic = sensor_state_topics(self.node_id, space_id, sensor_id)
            desired.update((state_topic, attr_topic))
            self._publish(topic, json.dumps(config, ensure_ascii=False))
            state_payload, attr_payload = sensor_state_payloads(state)
            if self._publish(state_topic, state_payload) and self._publish(attr_topic, attr_payload):
                published_states += 1
        event_types = self._collect_event_types()
        desired.add(event_discovery_topic(self.prefix, self.node_id))
        self._publish_event_config(event_types)
        with self._lock:
            stale = sorted(self._retained - desired)
        # HA 不会主动通知实体删除：向差集主题发布空 payload 清除 broker 上的 retained 消息。
        for topic in stale:
            self._publish(topic, "")
            with self._lock:
                self._retained.discard(topic)
        return {
            "ok": True,
            "enabled": True,
            "entities": self._entity_count(),
            "states": len(states),
            "published_states": published_states,
            "removed": len(stale),
            "event_types": list(event_types),
        }

    def refresh(self) -> dict[str, Any]:
        """手动重新发布配置与状态（新传感器/规则或删除清理）；未启用/未连接返回 ok=False。"""
        if not self.enabled:
            return {
                "ok": False, "enabled": False,
                "error": "HA Discovery 未启用（CAMWATCH_HA_DISCOVERY_ENABLED=0）",
                "entities": 0, "states": 0, "removed": 0,
            }
        if not self._running or not self._connected:
            return {
                "ok": False, "enabled": True,
                "error": self._last_error or "HA Discovery 未连接 MQTT",
                "entities": self._entity_count(), "states": 0, "removed": 0,
            }
        return self._publish_snapshot()

    def _on_sensor(self, payload: Any) -> None:
        """sensor 事件：发布对应 binary_sensor 状态；首次见到的传感器自动补发配置。"""
        if not self.enabled or not self._running or not self._connected:
            return
        if not isinstance(payload, Mapping):
            return
        try:
            space_id = str(payload.get("space_id") or "")
            sensor_id = str(payload.get("sensor_id") or "")
            if not space_id or not sensor_id:
                return
            config_topic = sensor_discovery_topic(self.prefix, self.node_id, space_id, sensor_id)
            with self._lock:
                known = config_topic in self._retained
            if not known:
                topic, config = build_sensor_discovery(
                    self.prefix, self.node_id, payload,
                    space_name=self._space_names().get(space_id, ""),
                )
                self._publish(topic, json.dumps(config, ensure_ascii=False))
            state_topic, attr_topic = sensor_state_topics(self.node_id, space_id, sensor_id)
            state_payload, attr_payload = sensor_state_payloads(payload)
            self._publish(state_topic, state_payload)
            self._publish(attr_topic, attr_payload)
        except Exception as exc:  # noqa: BLE001 - 总线处理器不能因坏载荷影响其它订阅者
            self._record_error(f"处理 sensor 事件失败: {exc}")

    def _on_incident(self, incident: Any) -> None:
        """incident 事件：发布 event 实体状态；出现新事件类型时补发 event_types 配置。"""
        if not self.enabled or not self._running or not self._connected:
            return
        try:
            event_type = str(
                _field(incident, "incident_type", "") or _field(incident, "rule_id", "") or ""
            ).strip()
            if not event_type:
                return
            with self._lock:
                known = list(self._event_types)
            if event_type not in known:
                self._publish_event_config([*known, event_type])
            self._publish(incident_state_topic(self.node_id), incident_event_payload(incident))
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"处理 incident 事件失败: {exc}")

    def stats(self) -> dict[str, Any]:
        """运行态（/api/health 的 home_assistant 段）。"""
        with self._lock:
            discovery = {
                "enabled": self.enabled,
                "running": self._running,
                "connected": self._connected,
                "prefix": self.prefix,
                "node_id": self.node_id,
                "availability_topic": availability_topic(self.node_id),
                "entities": sum(1 for topic in self._retained if topic.endswith("/config")),
                "published": self._published,
                "errors": self._errors,
                "last_error": self._last_error,
            }
        return {
            "discovery": discovery,
            "notify": ha_notifier_stats(self.notifier, self.settings),
        }
