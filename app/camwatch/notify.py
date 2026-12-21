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
import time
from typing import Any, Protocol, runtime_checkable

from .models import Incident, NotificationPolicy
from .timeutil import get_timezone_name, now_local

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


class PolicyNotifier:
    """通知策略外挂层：包裹真实 Notifier，在 publish 前施加静默/去重策略。

    设计要点：
      - 实现同一 Notifier 协议，deps.py 里装配为 on_incident = PolicyNotifier(...).publish；
        策略为空（未启用）时完全透传，行为与改造前一致。
      - 决策（quiet/suppressed/dedup_skipped/group_count）写回 incident.evidence.notify_decision，
        供评估与排障读取——这是判断"通知是否被策略吞掉"的唯一依据。
      - 静默期不补发（已确认取舍）：窗口内事件照常落库、只记 suppressed 计数，
        时段结束不发历史消息。
      - 去重窗口按 (camera, scope, type) 计数；窗口内首条放行、后续累计。
        内存态，进程重启即清零（通知是即时语义，无需跨进程持久化）。
      - critical 事件可在静默时段穿透（allow_critical，按窗口配置）。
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
    ) -> None:
        self._inner = inner
        self._get_policy = get_policy          # callable(camera_id) -> NotificationPolicy | None
        self._db = db                          # 用于回写决策，可为 None（测试可省）
        self._default_policy = default_policy  # 摄像头未配置时沿用；None = 透传老行为
        self._passthrough = frozenset(quiet_passthrough_severities)
        self._now_fn = now_fn or now_local     # 可注入，便于测试静默窗口
        self._mono_fn = mono_fn or time.monotonic  # 可注入，便于测试去重窗口
        self._lock = threading.Lock()
        # key -> (window_started_ts, count)；window 用单调时钟，避免系统时钟跳变。
        self._dedup: dict[tuple[str, str, str], tuple[float, int]] = {}
        # 摄像头静默状态统计：camera_id -> (本地日期 YYYY-MM-DD, 当日抑制条数)，
        # 供 /api/status 展示。按天自动清零——旧版是进程累计值却叫"今日"，跨天会严重误导。
        self._suppressed_today: dict[str, tuple[str, int]] = {}

    # ---- 静默时段判定 ----
    @staticmethod
    def _window_hits(window: Any, now: Any) -> bool:
        """判断当前时刻是否落在某个静默窗口内（支持跨天、星期过滤）。"""
        # 星期：0=周一..6=周日，与 QuietWindow.days 一致；空 = 每天。
        days = getattr(window, "days", None) or []
        if days and now.weekday() not in days:
            return False
        try:
            sh, sm = (int(x) for x in window.start.split(":"))
            eh, em = (int(x) for x in window.end.split(":"))
        except (ValueError, AttributeError):
            return False
        start_min, end_min = sh * 60 + sm, eh * 60 + em
        now_min = now.hour * 60 + now.minute
        if start_min == end_min:
            return False  # 零长度窗口视为无效
        if start_min < end_min:
            return start_min <= now_min < end_min
        # 跨天窗口：22:00–07:00 → now>=22:00 或 now<07:00
        return now_min >= start_min or now_min < end_min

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
        quiet_now, _ = self._in_quiet(policy, self._now_fn())
        return {
            "configured": configured,
            "enabled": bool(getattr(policy, "enabled", True)),
            "quiet_now": bool(quiet_now),
            "suppressed_today": self.suppressed_count(camera_id),
            "dedup_window_s": float(getattr(policy, "dedup_window_s", 0) or 0),
        }

    def _in_quiet(self, policy: NotificationPolicy, now: Any) -> tuple[bool, bool]:
        """返回 (是否静默, 命中的窗口里是否任一个允许 critical 穿透)。

        必须遍历完所有命中窗口再返回：多个窗口重叠时，若第一个命中窗口不允许
        穿透就提前 return，会吞掉另一个窗口的 allow_critical=True，导致摔倒/漏水
        这类 critical 告警在静默时段被静默丢弃——最不能发生的静默失效。
        """
        allow_critical = False
        in_quiet = False
        for w in policy.quiet_windows:
            if not self._window_hits(w, now):
                continue
            in_quiet = True
            if bool(getattr(w, "allow_critical", True)):
                allow_critical = True
        return in_quiet, allow_critical

    # ---- 去重判定 ----
    def _dedup_key(self, incident: Incident, policy: NotificationPolicy) -> tuple[str, str, str] | None:
        window_s = float(getattr(policy, "dedup_window_s", 0) or 0)
        if window_s <= 0:
            return None
        scope = getattr(policy, "dedup_scope", "rule") or "rule"
        if scope == "rule":
            mid = incident.rule_id or ""
        elif scope == "camera":
            mid = ""
        else:  # type
            mid = incident.incident_type or ""
        return (incident.camera_id or "", scope, mid)

    def publish(self, incident: Incident) -> bool:
        """施加策略后决定是否调用内层 notifier；任何异常都吞掉，绝不影响落库。"""
        decision: dict[str, Any] = {
            "quiet": False, "suppressed": False,
            "dedup_skipped": False, "group_count": 0,
        }
        try:
            policy = self._resolve_policy(incident.camera_id)
            if policy is None or not getattr(policy, "enabled", True):
                # 无策略 = 老行为：直接透传，不写决策（保持旧事件视图干净）。
                return bool(self._inner.publish(incident))

            # 1) 静默时段
            now = self._now_fn()
            in_quiet, allow_critical = self._in_quiet(policy, now)
            decision["quiet"] = in_quiet
            severity = (incident.severity or "").lower()
            critical_passthrough = severity in self._passthrough
            if in_quiet and not (allow_critical and critical_passthrough):
                decision["suppressed"] = True
                self._bump_suppressed(incident.camera_id)
                # 静默期不补发：只落库 + 计数，不发通知。
                self._write_decision(incident, decision)
                return False

            # 2) 去重/聚合
            key = self._dedup_key(incident, policy)
            window_s = float(getattr(policy, "dedup_window_s", 0) or 0)
            if key is not None:
                mono = self._mono_fn()
                with self._lock:
                    prev = self._dedup.get(key)
                    if prev is None or mono - prev[0] >= window_s:
                        self._dedup[key] = (mono, 1)  # 窗口内首条：放行
                        decision["group_count"] = 1
                    else:
                        count = prev[1] + 1
                        self._dedup[key] = (prev[0], count)
                        decision["dedup_skipped"] = True
                        decision["group_count"] = count
                        self._write_decision(incident, decision)
                        return False

            # 放行：调用内层通知器
            ok = bool(self._inner.publish(incident))
            self._write_decision(incident, decision)
            return ok
        except Exception as exc:  # noqa: BLE001
            logger.warning("通知策略执行失败，降级为透传: %s", exc)
            try:
                return bool(self._inner.publish(incident))
            except Exception:  # noqa: BLE001
                return False

    def _write_decision(self, incident: Incident, decision: dict[str, Any]) -> None:
        # 同对象回写 + DB 持久化双管：同一进程内其他读取者能看到，DB 供评估跨进程读取。
        evidence = dict(incident.evidence or {})
        evidence["notify_decision"] = dict(decision)
        incident.evidence = evidence
        if self._db is not None:
            try:
                self._db.update_incident_notify_decision(incident.id, decision)
            except Exception as exc:  # noqa: BLE001
                logger.warning("通知决策回写失败: %s", exc)

    def _today_key(self) -> str:
        """当前本地日期，作为"今日抑制"的清零边界（now_fn 可注入以便测试跨天）。"""
        now = self._now_fn()
        try:
            return now.date().isoformat()
        except AttributeError:  # 注入的 now_fn 返回不带 date() 的对象时降级
            return str(now)[:10]

    def _bump_suppressed(self, camera_id: str) -> None:
        """记一条当日抑制；跨天则从 1 重新计。"""
        day = self._today_key()
        with self._lock:
            cur = self._suppressed_today.get(camera_id)
            self._suppressed_today[camera_id] = (
                (day, 1) if cur is None or cur[0] != day else (day, cur[1] + 1)
            )

    def suppressed_count(self, camera_id: str) -> int:
        day = self._today_key()
        with self._lock:
            cur = self._suppressed_today.get(camera_id)
            return cur[1] if cur is not None and cur[0] == day else 0

    def close(self) -> None:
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
