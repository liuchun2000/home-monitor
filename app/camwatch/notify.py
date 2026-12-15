"""事件通知：把落库的 Incident 发布到外部总线（当前实现 MQTT / emqx）。

设计要点：
  - Notifier 是协议，on_incident 回调只认 publish(incident)；MqttNotifier 与
    NoopNotifier 可互换，未启用或没装 paho 时自动退回 Noop，不让通知故障影响落库。
  - paho 客户端延迟导入、后台 loop_start 自动重连；publish 用 QoS 1，
    qos>0 时 paho 内部有 in-flight 队列，线程安全，可被多个 worker 线程并发调用。
  - 主题： <prefix>/<camera_id>/<incident_type>；payload 是结构化 JSON，
    供 Home Assistant / Node-RED / 自建订阅者消费。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Protocol, runtime_checkable

from .models import Incident
from .timeutil import get_timezone_name

logger = logging.getLogger(__name__)


@runtime_checkable
class Notifier(Protocol):
    def publish(self, incident: Incident) -> bool:
        """发布一条事件，成功返回 True；失败不应抛异常（由调用方兜底）。"""
        ...

    def close(self) -> None:
        ...


class NoopNotifier:
    """空通知器：未启用通知或缺少依赖时使用，行为等价于关闭。"""

    def publish(self, incident: Incident) -> bool:
        return False

    def close(self) -> None:
        pass


class MqttNotifier:
    """把事件发布到 MQTT broker（如本地 emqx）。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        topic_prefix: str = "camwatch/incident",
        qos: int = 1,
        username: str = "",
        password: str = "",
        client_id: str = "camwatch",
        keepalive: int = 30,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.topic_prefix = topic_prefix.rstrip("/")
        self.qos = int(qos)
        self.username = username
        self.password = password
        self.client_id = client_id
        self.keepalive = keepalive

        self._client: Any = None
        self._lock = threading.Lock()
        self._connected = False
        self._client = self._make_client()

    def _make_client(self) -> Any:
        try:
            import paho.mqtt.client as mqtt  # 延迟导入
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(f"未安装 paho-mqtt，无法启用 MQTT 通知: {exc}") from exc

        # paho 2.x 需要显式 CallbackAPIVersion，1.x 无此参数；做兼容。
        try:
            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id=self.client_id,
                clean_session=True,
            )
        except (AttributeError, TypeError):
            client = mqtt.Client(client_id=self.client_id, clean_session=True)

        if self.username:
            client.username_pw_set(self.username, self.password or None)

        def on_connect(c: Any, userdata: Any, flags: Any, reason_code: Any, *args: Any) -> None:
            ok = str(reason_code) in ("0", "Success", "Connection accepted")
            self._connected = ok
            logger.info("MQTT 已连接 %s:%d (reason=%s)", self.host, self.port, reason_code)

        def on_disconnect(c: Any, userdata: Any, *args: Any) -> None:
            self._connected = False
            logger.warning("MQTT 断开 %s:%d，paho 将自动重连", self.host, self.port)

        # VERSION2 回调签名带 reason_code/properties；VERSION1 是 (client, userdata, flags, rc)。
        # 用宽松签名兼容两种，避免绑定时因参数个数报错。
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.reconnect_on_failure = True
        return client

    def start(self) -> None:
        with self._lock:
            if self._client is None:
                return
            try:
                self._client.connect_async(self.host, self.port, self.keepalive)
                self._client.loop_start()
                logger.info("MQTT 通知已启动: %s:%d topic=%s/#", self.host, self.port, self.topic_prefix)
            except Exception as exc:  # noqa: BLE001
                logger.warning("MQTT 启动失败（不影响主应用）: %s", exc)

    @staticmethod
    def payload(incident: Incident) -> str:
        data = incident.model_dump()
        # ts 在 Incident 生成/读入时已按配置时区规范化（带 +08:00 等偏移），
        # 同时把时区名一并推送，消费方无需猜测偏移含义。
        data["ts"] = incident.ts
        data["timezone"] = get_timezone_name()
        return json.dumps(data, ensure_ascii=False)

    def topic(self, incident: Incident) -> str:
        safe_cam = (incident.camera_id or "unknown").replace("/", "_")
        safe_type = (incident.incident_type or "unknown").replace("/", "_")
        return f"{self.topic_prefix}/{safe_cam}/{safe_type}"

    def publish(self, incident: Incident) -> bool:
        """发布事件；任何异常都吞掉并记日志，保证不影响落库主流程。"""
        with self._lock:
            client = self._client
        if client is None:
            return False
        try:
            info = client.publish(self.topic(incident), self.payload(incident), qos=self.qos)
            # qos>0 的 wait_for_publish 确保进入发送队列；超时不阻塞主流程太久。
            info.wait_for_publish(timeout=2.0)
            return info.rc == 0  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            logger.warning("MQTT 发布事件失败: %s", exc)
            return False

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:  # noqa: BLE001
                pass


def build_notifier(settings: Any) -> Notifier:
    """按配置构建通知器；未启用或缺依赖时返回 NoopNotifier。"""
    enabled = bool(getattr(settings, "mqtt_enabled", False))
    if not enabled:
        return NoopNotifier()
    try:
        notifier = MqttNotifier(
            settings.mqtt_host,
            settings.mqtt_port,
            topic_prefix=settings.mqtt_topic_prefix,
            qos=settings.mqtt_qos,
            username=getattr(settings, "mqtt_username", "") or "",
            password=getattr(settings, "mqtt_password", "") or "",
        )
        notifier.start()
        return notifier
    except Exception as exc:  # noqa: BLE001 - 通知装配失败不该拖垮应用启动
        logger.warning("MQTT 通知不可用，已降级为 Noop: %s", exc)
        return NoopNotifier()
