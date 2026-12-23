"""通知策略扩展点（契约 1.3）：决定已落库事件是否立即发布。

与 ``Notifier``（往哪儿发：MQTT / Webhook / 空实现）正交：``NotifyPolicy`` 负责
「发不发」——静默时段、去重聚合、严重级别穿透等裁决；默认实现
``DefaultNotifyPolicy`` 与拆分前 ``PolicyNotifier`` 内联的 A 组策略逐条等价。

公开导入面::

    from camwatch.plugins import NotifyDecision, NotifyPolicy

第三方实现要点：
  - 工厂签名 ``(settings) -> 实例``，在工厂函数或类上声明 ``camwatch_contract``；
  - ``bind(publish)`` 由宿主注入延迟投递回调（如去重窗口摘要），不需要时写 ``pass``；
  - ``decide(incident, policy)`` 返回 ``NotifyDecision``：``deliver=False`` 表示不发，
    ``evidence()`` 会写入 ``incident.evidence.notify_decision`` 与事件库；
  - 宿主已处理「未配置策略 / enabled=False」透传，不会调用 ``decide``；
  - ``flush_due(now_mono=None)`` 结算到期窗口并返回已投递条数（无延迟投递返 0）；
  - ``describe(camera_id, policy)`` 返回运行态（``quiet_now`` / ``suppressed_today`` /
    ``dedup_window_s``），并入 ``/api/status`` 的 ``notify`` 字段；
  - ``close()`` 由宿主在应用关闭时调用，取消后台定时器。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol, runtime_checkable

from .models import Incident, NotificationPolicy
from .timeutil import now_iso, now_local

logger = logging.getLogger(__name__)

__all__ = ["NotifyDecision", "NotifyPolicy", "DefaultNotifyPolicy"]


@dataclass
class NotifyDecision:
    """单条事件的通知裁决；``deliver=True`` 才会调用内层 Notifier 发布。"""

    deliver: bool = True
    quiet: bool = False
    suppressed: bool = False
    dedup_skipped: bool = False
    group_count: int = 0
    reason: str = ""

    def evidence(self) -> dict[str, Any]:
        """写回 ``evidence.notify_decision`` 的结构化裁决（默认策略字段与旧版一致）。"""
        data: dict[str, Any] = {
            "quiet": self.quiet,
            "suppressed": self.suppressed,
            "dedup_skipped": self.dedup_skipped,
            "group_count": self.group_count,
        }
        if self.reason:
            data["reason"] = self.reason
        return data


@runtime_checkable
class NotifyPolicy(Protocol):
    """通知策略协议：可插拔的「发不发」裁决器（鸭子类型，无需继承）。"""

    def bind(self, publish: Callable[[Incident], bool]) -> None:
        """宿主注入延迟投递回调（摘要/补发）；不需要延迟投递时实现为空函数。"""
        ...

    def decide(self, incident: Incident, policy: NotificationPolicy) -> NotifyDecision:
        """对一条事件给出裁决；应为纯决策，投递由宿主按 ``deliver`` 执行。"""
        ...

    def flush_due(self, now_mono: float | None = None) -> int:
        """结算到期的延迟投递（如摘要），返回实际投递条数。"""
        ...

    def describe(self, camera_id: str, policy: NotificationPolicy) -> dict[str, Any]:
        """返回该路摄像头的策略运行态，至少含 quiet_now / suppressed_today / dedup_window_s。"""
        ...

    def close(self) -> None:
        """释放定时器等资源（应用关闭时调用）。"""
        ...


@dataclass
class _DedupWindow:
    """单个去重/聚合窗口的内存态记录。"""

    started: float
    count: int
    camera_id: str
    space_id: str
    rule_id: str
    incident_type: str
    severity: str
    title: str
    first_incident_id: str
    last_incident_id: str
    first_ts: str
    last_ts: str
    window_s: float
    summary_notify: bool


class DefaultNotifyPolicy:
    """默认通知策略：静默时段 / critical 穿透 / 去重聚合 / 窗口结束摘要。

    设计要点：
      - 静态时段判定与去重窗口逻辑逐条保持拆分前 ``PolicyNotifier`` 的语义：
        决策字段 quiet/suppressed/dedup_skipped/group_count 与旧版完全一致；
      - 静默期不补发（已确认取舍）：窗口内事件照常落库、只记 suppressed 计数，
        时段结束不发历史消息；
      - 去重窗口按 (camera, scope, type) 计数；窗口内首条放行、后续累计。
        内存态，进程重启即清零（通知是即时语义，无需跨进程持久化）；
      - summary_notify=True 时，去重窗口结束补发一条"同类 N 条"摘要（count<=1 不补，
        避免与首条通知重复）；后台 timer 到点触发，也可由 flush_due() 主动/测试触发；
      - critical 事件可在静默时段穿透（allow_critical，按窗口配置）。
    """

    def __init__(
        self,
        *,
        quiet_passthrough_severities: tuple[str, ...] = ("critical",),
        now_fn: Any = None,
        mono_fn: Any = None,
    ) -> None:
        self._publisher: Callable[[Incident], bool] | None = None
        self._passthrough = frozenset(quiet_passthrough_severities)
        self._now_fn = now_fn or now_local     # 可注入，便于测试静默窗口
        self._mono_fn = mono_fn or time.monotonic  # 可注入，便于测试去重窗口
        # 注入自定义单调时钟时不允许后台线程真实等待（时钟可能永不走），由 flush_due 驱动；
        # 生产路径（默认 time.monotonic）才启动 timer 按时收尾摘要。
        self._auto_timer = mono_fn is None
        self._lock = threading.Lock()
        # key -> _DedupWindow；window 用单调时钟，避免系统时钟跳变。
        self._dedup: dict[tuple[str, str, str], _DedupWindow] = {}
        # key -> 聚合摘要 timer（仅在 summary_notify=True 且窗口开启时存在）
        self._timers: dict[tuple[str, str, str], threading.Timer] = {}
        # 摄像头静默状态统计：camera_id -> (本地日期 YYYY-MM-DD, 当日抑制条数)，
        # 供 /api/status 展示。按天自动清零——旧版是进程累计值却叫"今日"，跨天会严重误导。
        self._suppressed_today: dict[str, tuple[str, int]] = {}

    def bind(self, publish: Callable[[Incident], bool]) -> None:
        self._publisher = publish

    # ---- 静默时段判定 ----
    @staticmethod
    def _window_hits(window: Any, now: Any) -> bool:
        """判断当前时刻是否落在某个静默窗口内（支持跨天、星期过滤）。

        days 语义是"窗口从哪一天开始"：跨天窗口（如周一 22:00–07:00）的
        次日 00:00–07:00 仍属于周一起始的窗口，因此凌晨段应检查昨天是否在
        days 内，而不是只检查 today.weekday()（旧实现在这里会失效）。
        """
        days = set(getattr(window, "days", None) or [])
        try:
            sh, sm = (int(x) for x in window.start.split(":"))
            eh, em = (int(x) for x in window.end.split(":"))
        except (ValueError, AttributeError):
            return False
        start_min, end_min = sh * 60 + sm, eh * 60 + em
        now_min = now.hour * 60 + now.minute
        if start_min == end_min:
            return False  # 零长度窗口视为无效
        today = now.weekday()
        if start_min < end_min:
            if not (start_min <= now_min < end_min):
                return False
            return not days or today in days
        # 跨天窗口：起点日 [start, 24:00) + 次日 [00:00, end)
        if now_min >= start_min:
            return not days or today in days
        if now_min < end_min:
            return not days or ((today - 1) % 7) in days
        return False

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
    def _dedup_key(
        self, incident: Incident, policy: NotificationPolicy
    ) -> tuple[str, str, str] | None:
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

    # ---- 裁决 ----
    def decide(self, incident: Incident, policy: NotificationPolicy) -> NotifyDecision:
        """施加静默/去重策略，返回裁决（不发布事件；摘要由 timer/flush_due 投递）。"""
        decision = NotifyDecision()

        # 1) 静默时段
        now = self._now_fn()
        in_quiet, allow_critical = self._in_quiet(policy, now)
        decision.quiet = in_quiet
        severity = (incident.severity or "").lower()
        critical_passthrough = severity in self._passthrough
        if in_quiet and not (allow_critical and critical_passthrough):
            decision.suppressed = True
            decision.deliver = False
            self._bump_suppressed(incident.camera_id)
            # 静默期不补发：只落库 + 计数，不发通知。
            return decision

        # 2) 去重/聚合
        key = self._dedup_key(incident, policy)
        window_s = float(getattr(policy, "dedup_window_s", 0) or 0)
        if key is not None and window_s > 0:
            mono = self._mono_fn()
            # 先结算已到期窗口（summary_notify 时补发摘要），避免旧窗口占用 key。
            self.flush_due(mono)
            with self._lock:
                prev = self._dedup.get(key)
                if prev is None:
                    entry = _DedupWindow(
                        started=mono,
                        count=1,
                        camera_id=incident.camera_id or "",
                        space_id=incident.space_id or "",
                        rule_id=incident.rule_id or "",
                        incident_type=incident.incident_type or "",
                        severity=incident.severity or "info",
                        title=incident.title or "",
                        first_incident_id=incident.id,
                        last_incident_id=incident.id,
                        first_ts=incident.ts or "",
                        last_ts=incident.ts or "",
                        window_s=window_s,
                        summary_notify=bool(getattr(policy, "summary_notify", False)),
                    )
                    self._dedup[key] = entry
                    decision.group_count = 1
                    arm = entry.summary_notify
                    started = entry.started
                else:
                    prev.count += 1
                    prev.last_incident_id = incident.id
                    prev.last_ts = incident.ts or prev.last_ts
                    decision.dedup_skipped = True
                    decision.deliver = False
                    decision.group_count = prev.count
                    arm = False
                    started = 0.0
            if decision.dedup_skipped:
                return decision
            if arm:
                self._arm_timer(key, window_s, started)

        return decision

    # ---- 去重窗口结束摘要（summary_notify） ----
    def _arm_timer(
        self, key: tuple[str, str, str], window_s: float, started: float,
    ) -> None:
        """为去重窗口安排一次到期 timer；同一 key 只保留最新窗口的 timer。"""
        if window_s <= 0 or not self._auto_timer:
            return
        old = self._timers.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(window_s + 0.05, self._on_timer, args=(key, started))
        timer.daemon = True
        self._timers[key] = timer
        timer.start()

    def _on_timer(self, key: tuple[str, str, str], started: float) -> None:
        try:
            with self._lock:
                entry = self._dedup.get(key)
                if entry is None or entry.started != started:
                    return
                # timer 到点即窗口结束：强制结算（不依赖注入时钟是否前进）
                self._timers.pop(key, None)
                self._dedup.pop(key, None)
                summary = self._summary_incident(entry)
            if summary is not None:
                self._publish_summary(summary)
        except Exception as exc:  # noqa: BLE001 - 摘要失败不能影响主链路
            logger.warning("通知摘要发送失败: %s", exc)

    def flush_due(self, now_mono: float | None = None) -> int:
        """结算所有已到期的去重窗口；summary_notify=True 且累计>1 时补发摘要。

        返回实际提交给内层通知器的摘要条数。decide 每次会先调一次，timer 负责
        在无后续事件时也能按时收尾；测试可注入 now_mono 精确触发。
        """
        now = self._mono_fn() if now_mono is None else float(now_mono)
        summaries: list[Incident] = []
        with self._lock:
            for key, entry in list(self._dedup.items()):
                if entry.window_s <= 0 or now - entry.started < entry.window_s:
                    continue
                self._dedup.pop(key, None)
                timer = self._timers.pop(key, None)
                if timer is not None:
                    timer.cancel()
                summary = self._summary_incident(entry)
                if summary is not None:
                    summaries.append(summary)
        sent = 0
        for summary in summaries:
            if self._publish_summary(summary):
                sent += 1
        return sent

    @staticmethod
    def _summary_incident(entry: _DedupWindow) -> Incident | None:
        """构造"同类 N 条"摘要事件；未开启摘要或窗口内只有首条时返回 None。"""
        if not entry.summary_notify or entry.count <= 1:
            return None
        now = now_iso()
        return Incident(
            camera_id=entry.camera_id,
            space_id=entry.space_id,
            rule_id=entry.rule_id,
            incident_type="notify_summary",
            severity="info",
            title=f"[聚合摘要] {entry.title or entry.incident_type} 同类事件 {entry.count} 条",
            detail=(
                f"去重窗口 {entry.window_s:g}s 内累计 {entry.count} 条同类事件已合并为一条摘要；"
                f"首条 {entry.first_ts}，末条 {entry.last_ts}"
            ),
            ts=now,
            event_ts=entry.first_ts,
            created_ts=now,
            evidence={
                "notify_summary": {
                    "count": entry.count,
                    "window_s": entry.window_s,
                    "camera_id": entry.camera_id,
                    "rule_id": entry.rule_id,
                    "incident_type": entry.incident_type,
                    "first_incident_id": entry.first_incident_id,
                    "last_incident_id": entry.last_incident_id,
                    "first_ts": entry.first_ts,
                    "last_ts": entry.last_ts,
                }
            },
        )

    def _publish_summary(self, summary: Incident) -> bool:
        if self._publisher is None:
            return False
        try:
            return bool(self._publisher(summary))
        except Exception as exc:  # noqa: BLE001
            logger.warning("通知摘要发布失败: %s", exc)
            return False

    def describe(self, camera_id: str, policy: NotificationPolicy) -> dict[str, Any]:
        quiet_now, _ = self._in_quiet(policy, self._now_fn())
        return {
            "quiet_now": bool(quiet_now),
            "suppressed_today": self.suppressed_count(camera_id),
            "dedup_window_s": float(getattr(policy, "dedup_window_s", 0) or 0),
        }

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
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
            self._dedup.clear()
        for timer in timers:
            timer.cancel()
