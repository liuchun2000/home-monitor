"""传感器 MQTT 订阅（M6）：把 broker 上报的读数转交 SensorFusionService。

设计要点：
  - 复用通知的 broker 连接配置（CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD），主题前缀
    独立（CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX，默认 camwatch/sensor），订阅 ``<prefix>/#``；
  - 主题约定 ``<prefix>/<space_id>/<sensor_id>``（也接受 ``<prefix>/<sensor_id>`` 或
    ``<prefix>``，缺失的空间/传感器 id 由 payload 提供）；payload 为 JSON 对象，含
    kind/state，可选 zone_id/ts/source；
  - paho 延迟导入；未安装/连接失败只记录 last_error 与告警，不影响主服务与其他功能；
  - 非法主题/JSON/校验失败计入 rejected 并告警，不抛出到 paho 线程。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

__all__ = ["SensorMqttSubscriber", "parse_sensor_message"]

logger = logging.getLogger(__name__)


def _decode_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"MQTT 载荷不是 UTF-8: {exc}") from exc
    else:
        text = str(payload or "")
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"MQTT 载荷不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("MQTT 载荷必须是 JSON 对象")
    return dict(data)


def parse_sensor_message(
    topic: str, payload: Any, *, topic_prefix: str = "camwatch/sensor"
) -> dict[str, Any]:
    """解析传感器 MQTT 主题+载荷为 ingest_payload 输入（失败抛 ValueError）。"""
    prefix = str(topic_prefix or "camwatch/sensor").strip().strip("/") or "camwatch/sensor"
    topic_text = str(topic or "").strip().strip("/")
    if topic_text == prefix:
        tail: list[str] = []
    elif topic_text.startswith(prefix + "/"):
        tail = topic_text[len(prefix) + 1:].split("/")
        if any(not part for part in tail):
            raise ValueError(f"传感器主题含空段: {topic!r}")
    else:
        raise ValueError(f"传感器主题 {topic!r} 不在前缀 {prefix!r} 下")
    if len(tail) > 2:
        raise ValueError(f"传感器主题层级过多: {topic!r}（应为 <prefix>/<space_id>/<sensor_id>）")
    data = _decode_payload(payload)
    if len(tail) == 2:
        data["space_id"], data["sensor_id"] = tail[0], tail[1]
    elif len(tail) == 1:
        data["sensor_id"] = tail[0]
    if not str(data.get("source") or "").strip():
        data["source"] = "mqtt"
    if not str(data.get("space_id") or "").strip():
        raise ValueError("传感器消息缺少 space_id（主题 <prefix>/<space_id>/<sensor_id> 或载荷字段）")
    if not str(data.get("sensor_id") or "").strip():
        raise ValueError("传感器消息缺少 sensor_id（主题或载荷字段）")
    return data


class SensorMqttSubscriber:
    """paho MQTT 订阅器：on_message → parse_sensor_message → service.ingest_payload。"""

    def __init__(
        self,
        settings: Any,
        service: Any,
        *,
        client: Any | None = None,
        client_factory: Any | None = None,
    ) -> None:
        self.settings = settings
        self.service = service
        self.host = str(getattr(settings, "mqtt_host", "127.0.0.1") or "127.0.0.1")
        self.port = int(getattr(settings, "mqtt_port", 1883) or 1883)
        self.username = str(getattr(settings, "mqtt_username", "") or "")
        self.password = str(getattr(settings, "mqtt_password", "") or "")
        self.topic_prefix = (
            str(getattr(settings, "sensor_mqtt_topic_prefix", "camwatch/sensor") or "")
            .strip().strip("/") or "camwatch/sensor"
        )
        self.client_id = str(
            getattr(settings, "sensor_mqtt_client_id", "camwatch-sensor") or "camwatch-sensor"
        )
        qos = getattr(settings, "sensor_mqtt_qos", 1)
        self.qos = max(0, min(int(1 if qos is None else qos), 2))
        self._client = client
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._running = False
        self._connected = False
        self.messages = 0
        self.accepted = 0
        self.rejected = 0
        self.last_error = ""

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "sensor_mqtt_enabled", False))

    def _record_error(self, message: str) -> None:
        with self._lock:
            self.last_error = message[:300]

    def _make_client(self) -> Any:
        try:
            import paho.mqtt.client as mqtt  # 延迟导入
        except ImportError as exc:  # pragma: no cover - 运行环境缺可选依赖
            raise RuntimeError(f"未安装 paho-mqtt，无法启用传感器 MQTT 订阅: {exc}") from exc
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
                try:
                    c.subscribe(f"{self.topic_prefix}/#", qos=self.qos)
                except Exception as exc:  # noqa: BLE001
                    self._record_error(f"订阅主题失败: {exc}")
                    logger.warning("传感器 MQTT 订阅失败 topic=%s/#: %s", self.topic_prefix, exc)
            logger.info(
                "传感器 MQTT 已连接 %s:%d (reason=%s) topic=%s/#",
                self.host, self.port, reason_code, self.topic_prefix,
            )

        def on_disconnect(c: Any, userdata: Any, *args: Any) -> None:
            self._connected = False
            logger.warning("传感器 MQTT 断开 %s:%d，paho 将自动重连", self.host, self.port)

        def on_message(c: Any, userdata: Any, msg: Any) -> None:
            topic = str(getattr(msg, "topic", "") or "")
            payload = getattr(msg, "payload", b"")
            self.handle_message(topic, payload)

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message

    def handle_message(self, topic: str, payload: Any) -> bool:
        """处理一条 MQTT 消息：解析并交给服务；成功返回 True，失败计入 rejected。"""
        with self._lock:
            self.messages += 1
        try:
            data = parse_sensor_message(topic, payload, topic_prefix=self.topic_prefix)
            self.service.ingest_payload(data, source="mqtt")
        except Exception as exc:  # noqa: BLE001 - paho 回调线程不能因坏消息/校验失败退出
            with self._lock:
                self.rejected += 1
            self._record_error(f"MQTT 传感器消息被拒绝 ({topic}): {exc}")
            logger.warning("传感器 MQTT 消息被拒绝 topic=%s: %s", topic, exc)
            return False
        with self._lock:
            self.accepted += 1
        return True

    def start(self) -> None:
        """连接 broker 并启动后台循环（已启动/未启用时跳过；失败只记录不抛）。"""
        if not self.enabled or self._running:
            return
        try:
            client = self._client
            if client is None:
                factory = self._client_factory
                client = factory() if callable(factory) else self._make_client()
                self._client = client
            self._bind(client)
            client.connect_async(self.host, self.port, 30)
            client.loop_start()
            self._running = True
            logger.info(
                "传感器 MQTT 订阅已启动: %s:%d topic=%s/#",
                self.host, self.port, self.topic_prefix,
            )
        except Exception as exc:  # noqa: BLE001
            self._record_error(f"传感器 MQTT 启动失败: {exc}")
            logger.warning("传感器 MQTT 启动失败（不影响主应用）: %s", exc)

    def close(self) -> None:
        was_active = self._running or self._connected
        client, self._client = self._client, None
        self._running = False
        self._connected = False
        if client is not None and was_active:
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:  # noqa: BLE001 - 关闭失败不阻断清理
                pass

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "running": self._running,
                "connected": self._connected,
                "topic_prefix": self.topic_prefix,
                "client_id": self.client_id,
                "messages": self.messages,
                "accepted": self.accepted,
                "rejected": self.rejected,
                "last_error": self.last_error,
            }
