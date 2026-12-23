"""事件通知：把落库的 Incident 发布到外部总线（当前实现 MQTT / emqx）。

设计要点：
  - Notifier 是协议，on_incident 回调只认 publish(incident)；MqttNotifier 与
    NoopNotifier 可互换，未启用或没装 paho 时自动退回 Noop，不让通知故障影响落库。
  - paho 客户端延迟导入、后台 loop_start 自动重连；publish 用 QoS 1，
    qos>0 时 paho 内部有 in-flight 队列，线程安全，可被多个 worker 线程并发调用。
  - 主题： <prefix>/<camera_id>/<incident_type>；payload 是结构化 JSON，
    供 Home Assistant / Node-RED / 自建订阅者消费。
  - 发不发的裁决（静默/去重/摘要）由可插拔的 ``NotifyPolicy`` 承担
    （默认实现 ``DefaultNotifyPolicy``，契约见 ``camwatch.plugins.NotifyPolicy``），
    ``PolicyNotifier`` 只做「解析策略配置 → 调用裁决 → 放行/写决策」。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, cast

from .contracts import IncidentView, Notifier
from .models import Incident
from .notify_policy import DefaultNotifyPolicy, NotifyDecision, NotifyPolicy
from .timeutil import get_timezone_name, now_local

__all__ = [
    "Notifier", "NoopNotifier", "MqttNotifier", "CompositeNotifier", "PolicyNotifier",
    "build_notifier", "NotifierConfigError", "parse_notifier_impls",
    "DefaultNotifyPolicy", "NotifyDecision", "NotifyPolicy",
]

logger = logging.getLogger(__name__)


class NotifierConfigError(ValueError):
    """通知器配置错误（单/多实现互斥、空实现名、重复实现）。"""


def parse_notifier_impls(settings: Any) -> list[str]:
    """解析 ``CAMWATCH_NOTIFIER_IMPLS``（逗号分隔有序列表）。

    - 与单实现 ``CAMWATCH_NOTIFIER_IMPL`` 互斥，同时配置直接报错，不留隐式优先级；
    - 空项 / 重复项报错；返回去空白、小写化后的实现名列表（空配置返回 ``[]``）。
    """
    single = str(getattr(settings, "notifier_impl", "") or "").strip()
    raw = str(getattr(settings, "notifier_impls", "") or "").strip()
    if single and raw:
        raise NotifierConfigError(
            "CAMWATCH_NOTIFIER_IMPL 与 CAMWATCH_NOTIFIER_IMPLS 互斥，请只配置一个"
        )
    if not raw:
        return []
    parts = [part.strip().lower() for part in raw.split(",")]
    if any(not part for part in parts):
        raise NotifierConfigError(f"CAMWATCH_NOTIFIER_IMPLS 含空实现名: {raw!r}")
    names: list[str] = []
    for part in parts:
        if part in names:
            raise NotifierConfigError(f"CAMWATCH_NOTIFIER_IMPLS 含重复实现 {part!r}")
        names.append(part)
    return names


class CompositeNotifier:
    """广播通知器：按配置顺序把事件发给所有成员通道。

    - ``publish`` 返回「任一通道成功」；单个成员抛错只记日志，不影响其它成员；
    - ``close`` 逐个关闭并隔离异常；
    - 策略裁决由外层 ``PolicyNotifier`` 做一次，再 fan-out 到各通道。
    """

    def __init__(self, members: list[Notifier]) -> None:
        self.members: list[Notifier] = list(members)

    def publish(self, incident: IncidentView) -> bool:
        ok = False
        for idx, member in enumerate(self.members):
            try:
                if member.publish(incident):
                    ok = True
            except Exception as exc:  # noqa: BLE001 - 单通道失败不影响其它通道与落库
                logger.warning(
                    "通知通道 #%d (%s) 发布失败: %s", idx, type(member).__name__, exc
                )
        return ok

    def close(self) -> None:
        for idx, member in enumerate(self.members):
            try:
                member.close()
            except Exception as exc:  # noqa: BLE001 - 关闭阶段逐个隔离
                logger.warning(
                    "通知通道 #%d (%s) 关闭失败: %s", idx, type(member).__name__, exc
                )


class NoopNotifier:
    """空通知器：未启用通知或缺少依赖时使用，行为等价于关闭。"""

    def publish(self, incident: IncidentView) -> bool:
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
        client.reconnect_on_failure = True  # type: ignore[attr-defined]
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
    def payload(incident: IncidentView) -> str:
        # 宿主实际传入完整 Incident；payload 透传全部字段，需要 model_dump。
        full = cast("Incident", incident)
        data = full.model_dump()
        # ts 在 Incident 生成/读入时已按配置时区规范化（带 +08:00 等偏移），
        # 同时把时区名一并推送，消费方无需猜测偏移含义。
        data["ts"] = full.ts
        data["timezone"] = get_timezone_name()
        return json.dumps(data, ensure_ascii=False)

    def topic(self, incident: IncidentView) -> str:
        safe_cam = (incident.camera_id or "unknown").replace("/", "_")
        safe_type = (incident.incident_type or "unknown").replace("/", "_")
        return f"{self.topic_prefix}/{safe_cam}/{safe_type}"

    def publish(self, incident: IncidentView) -> bool:
        """发布事件；任何异常都吞掉并记日志，保证不影响落库主流程。"""
        with self._lock:
            client = self._client
        if client is None:
            return False
        try:
            info = client.publish(self.topic(incident), self.payload(incident), qos=self.qos)
            # qos>0 的 wait_for_publish 确保进入发送队列；超时不阻塞主流程太久。
            info.wait_for_publish(timeout=2.0)
            return info.rc == 0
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



class PolicyNotifier:
    """通知策略外挂层：包裹真实 Notifier，把裁决交给可插拔的 NotifyPolicy 执行。

    设计要点：
      - 实现同一 Notifier 协议，装配为 on_incident = PolicyNotifier(...).publish；
        策略为空（未启用/未配置）时完全透传，不写决策，行为与改造前一致。
      - 裁决逻辑默认由 ``DefaultNotifyPolicy`` 承担（静默/去重/摘要/穿透）；
        第三方可通过 ``CAMWATCH_NOTIFY_POLICY_IMPL`` 替换（契约见
        ``camwatch.plugins.NotifyPolicy``）。
      - 决策（quiet/suppressed/dedup_skipped/group_count[/reason]）写回
        ``incident.evidence.notify_decision`` 并可选持久化到 DB，供评估与排障读取
        ——这是判断"通知是否被策略吞掉"的唯一依据。
      - 策略执行异常时降级为直接透传，避免通知策略故障影响落库主链路。
    """

    def __init__(
        self,
        inner: Notifier,
        get_policy: Any,
        db: Any = None,
        *,
        default_policy: Any = None,
        quiet_passthrough_severities: tuple[str, ...] = ("critical",),
        now_fn: Any = None,
        mono_fn: Any = None,
        engine: Any = None,
    ) -> None:
        self._inner = inner
        self._get_policy = get_policy          # callable(camera_id) -> NotificationPolicy | None
        self._db = db                          # 用于回写决策，可为 None（测试可省）
        self._default_policy = default_policy  # 摄像头未配置时沿用；None = 透传老行为
        self._now_fn = now_fn or now_local
        if engine is None:
            engine = DefaultNotifyPolicy(
                quiet_passthrough_severities=quiet_passthrough_severities,
                now_fn=now_fn,
                mono_fn=mono_fn,
            )
        self._engine = engine
        # 宿主把延迟投递通道（摘要等）交给策略；策略可选用。
        bind = getattr(engine, "bind", None)
        if callable(bind):
            bind(self._publish_summary)

    def _resolve_policy(self, camera_id: str) -> Any:
        """摄像头级策略优先，未配置回落到全局默认；两者都没有返回 None（透传）。"""
        raw = self._get_policy(camera_id) if self._get_policy else None
        if raw is not None:
            return raw
        return self._default_policy

    def describe(self, camera_id: str) -> dict[str, Any]:
        """暴露该路当前策略状态，供 /api/status 运行状态页展示。"""
        configured = bool(self._get_policy(camera_id)) if self._get_policy else False
        policy = self._resolve_policy(camera_id)
        if policy is None:
            return {"configured": False, "enabled": False, "quiet_now": False,
                    "suppressed_today": 0, "dedup_window_s": 0.0}
        detail: dict[str, Any] = {}
        describe = getattr(self._engine, "describe", None)
        if callable(describe):
            try:
                detail = dict(describe(camera_id, policy) or {})
            except Exception as exc:  # noqa: BLE001 - 运行态展示失败不影响主链路
                logger.warning("通知策略运行态读取失败: %s", exc)
        return {
            "configured": configured,
            "enabled": bool(getattr(policy, "enabled", True)),
            "quiet_now": bool(detail.get("quiet_now", False)),
            "suppressed_today": int(
                detail.get("suppressed_today", self.suppressed_count(camera_id))
            ),
            "dedup_window_s": float(
                detail.get("dedup_window_s", getattr(policy, "dedup_window_s", 0) or 0)
            ),
            **{k: v for k, v in detail.items()
               if k not in {"quiet_now", "suppressed_today", "dedup_window_s"}},
        }

    def publish(self, incident: IncidentView) -> bool:
        """施加策略后决定是否调用内层 notifier；任何异常都吞掉，绝不影响落库。"""
        try:
            policy = self._resolve_policy(incident.camera_id)
            if policy is None or not getattr(policy, "enabled", True):
                # 无策略 = 老行为：直接透传，不写决策（保持旧事件视图干净）。
                return bool(self._inner.publish(incident))

            decision = self._engine.decide(incident, policy)
            data = decision.evidence()
            if not decision.deliver:
                self._write_decision(incident, data)
                return False

            # 放行：调用内层通知器
            ok = bool(self._inner.publish(incident))
            self._write_decision(incident, data)
            return ok
        except Exception as exc:  # noqa: BLE001
            logger.warning("通知策略执行失败，降级为透传: %s", exc)
            try:
                return bool(self._inner.publish(incident))
            except Exception:  # noqa: BLE001
                return False

    def flush_due(self, now_mono: float | None = None) -> int:
        """结算所有已到期的延迟投递（默认策略下为摘要），返回投递条数。"""
        flush = getattr(self._engine, "flush_due", None)
        if not callable(flush):
            return 0
        return int(flush(now_mono))

    def suppressed_count(self, camera_id: str) -> int:
        """该路今日被静默抑制的条数（策略未提供统计时返回 0）。"""
        count = getattr(self._engine, "suppressed_count", None)
        if not callable(count):
            return 0
        return int(count(camera_id))

    def _publish_summary(self, summary: IncidentView) -> bool:
        try:
            return bool(self._inner.publish(summary))
        except Exception as exc:  # noqa: BLE001
            logger.warning("通知摘要发布失败: %s", exc)
            return False

    def _write_decision(self, incident: IncidentView, decision: dict[str, Any]) -> None:
        # 同对象回写 + DB 持久化双管：同一进程内其他读取者能看到，DB 供评估跨进程读取。
        full = cast("Incident", incident)
        evidence = dict(full.evidence or {})
        evidence["notify_decision"] = dict(decision)
        full.evidence = evidence
        if self._db is not None:
            try:
                self._db.update_incident_notify_decision(full.id, decision)
            except Exception as exc:  # noqa: BLE001
                logger.warning("通知决策回写失败: %s", exc)

    def swap_inner(self, new_inner: Notifier) -> Notifier:
        """热替换内层通知器（1.5 组件重载），返回旧实例供调用方关闭。"""
        old = self._inner
        self._inner = new_inner
        return old

    def swap_engine(self, new_engine: Any) -> Any:
        """热替换通知策略引擎（1.5 组件重载）并重新绑定延迟投递回调，返回旧引擎。"""
        old = self._engine
        self._engine = new_engine
        bind = getattr(new_engine, "bind", None)
        if callable(bind):
            try:
                bind(self._publish_summary)
            except Exception as exc:  # noqa: BLE001 - 绑定失败不阻断重载
                logger.warning("通知策略 bind 失败: %s", exc)
        return old

    def close(self) -> None:
        close = getattr(self._engine, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("通知策略关闭失败: %s", exc)
        self._inner.close()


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
