"""P1-4 通知策略拆分等价表：PolicyNotifier + NotifyPolicy 与拆分前内联策略逐条一致。

拆分前静默/去重/摘要逻辑内联在 PolicyNotifier；拆分后由 DefaultNotifyPolicy 承担。
本文件用表驱动方式固化「裁决输入 → (是否发布, evidence.notify_decision)」对照表，
期望值直接取自拆分前实现语义与既有 test_notify_policy / test_p0_p1_fixes 断言：

  - 无策略 / enabled=False：透传且不写决策（evidence 中无 notify_decision）；
  - 静默窗口抑制普通事件、窗口外放行、跨天（含星期起始日）判定；
  - critical 可穿透 / 窗口禁止穿透 / 多窗口重叠取 OR；
  - 去重 scope=rule/camera/type 的 key 隔离、首条放行后续跳过、窗口过期重放行；
  - 摘要窗口结束补发一条且仅补发一次；异常时降级透传。

运行：
    cd app && .venv/bin/python -m pytest tests/test_notify_policy_equivalence.py -q
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.models import Incident, NotificationPolicy, QuietWindow  # noqa: E402
from camwatch.notify import (  # noqa: E402
    DefaultNotifyPolicy,
    NotifyDecision,
    PolicyNotifier,
)
from camwatch.plugins import NotifyPolicy  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")


class RecordingNotifier:
    def __init__(self) -> None:
        self.published: list[Incident] = []

    def publish(self, incident: Incident) -> bool:
        self.published.append(incident)
        return True

    def close(self) -> None:
        pass


def _decision(
    *, deliver: bool = True, quiet: bool = False, suppressed: bool = False,
    dedup_skipped: bool = False, group_count: int = 0,
) -> dict[str, Any]:
    return {
        "quiet": quiet,
        "suppressed": suppressed,
        "dedup_skipped": dedup_skipped,
        "group_count": group_count,
    }


NO_DECISION = None  # 透传路径不写 notify_decision

# 每一步：incident 关键字、单调时钟读数、期望发布结果、期望决策（None=不写决策）
SCENARIOS: list[dict[str, Any]] = [
    {
        "name": "无策略直接透传且不写决策",
        "policy": None,
        "now": (2026, 12, 21, 11, 0),
        "steps": [{"incident": {}, "mono": 0.0, "deliver": True, "decision": NO_DECISION}],
    },
    {
        "name": "策略 enabled=False 透传且不写决策",
        "policy": NotificationPolicy(enabled=False),
        "now": (2026, 12, 21, 11, 0),
        "steps": [{"incident": {}, "mono": 0.0, "deliver": True, "decision": NO_DECISION}],
    },
    {
        "name": "静默窗口内普通事件被抑制",
        "policy": NotificationPolicy(quiet_windows=[QuietWindow(start="10:00", end="12:00")]),
        "now": (2026, 12, 21, 11, 0),
        "steps": [{
            "incident": {}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "静默窗口外正常放行",
        "policy": NotificationPolicy(quiet_windows=[QuietWindow(start="10:00", end="12:00")]),
        "now": (2026, 12, 21, 14, 0),
        "steps": [{"incident": {}, "mono": 0.0, "deliver": True, "decision": _decision()}],
    },
    {
        "name": "跨天窗口 23:30 命中",
        "policy": NotificationPolicy(quiet_windows=[QuietWindow(start="22:00", end="07:00")]),
        "now": (2026, 12, 21, 23, 30),
        "steps": [{
            "incident": {}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "跨天窗口次日 06:30 仍命中",
        "policy": NotificationPolicy(quiet_windows=[QuietWindow(start="22:00", end="07:00")]),
        "now": (2026, 12, 21, 6, 30),
        "steps": [{
            "incident": {}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "跨天窗口 12:30 不命中",
        "policy": NotificationPolicy(quiet_windows=[QuietWindow(start="22:00", end="07:00")]),
        "now": (2026, 12, 21, 12, 30),
        "steps": [{"incident": {}, "mono": 0.0, "deliver": True, "decision": _decision()}],
    },
    {
        "name": "days=[0] 周一静默",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="00:00", end="23:59", days=[0])
        ]),
        "now": (2026, 12, 21, 10, 0),  # 周一
        "steps": [{
            "incident": {}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "days=[0] 周二放行",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="00:00", end="23:59", days=[0])
        ]),
        "now": (2026, 12, 22, 10, 0),  # 周二
        "steps": [{"incident": {}, "mono": 0.0, "deliver": True, "decision": _decision()}],
    },
    {
        "name": "critical 在 allow_critical 窗口内穿透",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="22:00", end="07:00", allow_critical=True)
        ]),
        "now": (2026, 12, 21, 23, 0),
        "steps": [{
            "incident": {"severity": "critical"}, "mono": 0.0, "deliver": True,
            "decision": _decision(quiet=True, suppressed=False),
        }],
    },
    {
        "name": "窗口 allow_critical=False 时 critical 也被抑制",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="22:00", end="07:00", allow_critical=False)
        ]),
        "now": (2026, 12, 21, 23, 0),
        "steps": [{
            "incident": {"severity": "critical"}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "重叠窗口任一允许穿透即放行 critical（普通事件仍抑制）",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="00:00", end="07:00", allow_critical=False),
            QuietWindow(start="22:00", end="02:00", allow_critical=True),
        ]),
        "now": (2026, 12, 21, 1, 0),
        "steps": [
            {
                "incident": {"severity": "critical"}, "mono": 0.0, "deliver": True,
                "decision": _decision(quiet=True, suppressed=False),
            },
            {
                "incident": {"severity": "warning"}, "mono": 0.0, "deliver": False,
                "decision": _decision(deliver=False, quiet=True, suppressed=True),
            },
        ],
    },
    {
        "name": "重叠窗口全部禁止穿透时 critical 仍被抑制",
        "policy": NotificationPolicy(quiet_windows=[
            QuietWindow(start="00:00", end="07:00", allow_critical=False),
            QuietWindow(start="22:00", end="02:00", allow_critical=False),
        ]),
        "now": (2026, 12, 21, 1, 0),
        "steps": [{
            "incident": {"severity": "critical"}, "mono": 0.0, "deliver": False,
            "decision": _decision(deliver=False, quiet=True, suppressed=True),
        }],
    },
    {
        "name": "去重首条放行 + 后续累计跳过 + 过期重放行",
        "policy": NotificationPolicy(dedup_window_s=60.0, dedup_scope="rule"),
        "now": (2026, 12, 21, 14, 0),
        "steps": [
            {"incident": {}, "mono": 0.0, "deliver": True,
             "decision": _decision(group_count=1)},
            {"incident": {}, "mono": 1.0, "deliver": False,
             "decision": _decision(deliver=False, dedup_skipped=True, group_count=2)},
            {"incident": {}, "mono": 2.0, "deliver": False,
             "decision": _decision(deliver=False, dedup_skipped=True, group_count=3)},
            {"incident": {}, "mono": 61.0, "deliver": True,
             "decision": _decision(group_count=1)},
        ],
    },
    {
        "name": "去重 scope=rule 不同规则互不抑制",
        "policy": NotificationPolicy(dedup_window_s=60.0, dedup_scope="rule"),
        "now": (2026, 12, 21, 14, 0),
        "steps": [
            {"incident": {"rule_id": "fall"}, "mono": 0.0, "deliver": True,
             "decision": _decision(group_count=1)},
            {"incident": {"rule_id": "stranger"}, "mono": 1.0, "deliver": True,
             "decision": _decision(group_count=1)},
        ],
    },
    {
        "name": "去重 scope=camera 跨规则同摄像头合并",
        "policy": NotificationPolicy(dedup_window_s=60.0, dedup_scope="camera"),
        "now": (2026, 12, 21, 14, 0),
        "steps": [
            {"incident": {"rule_id": "fall"}, "mono": 0.0, "deliver": True,
             "decision": _decision(group_count=1)},
            {"incident": {"rule_id": "stranger"}, "mono": 1.0, "deliver": False,
             "decision": _decision(deliver=False, dedup_skipped=True, group_count=2)},
        ],
    },
    {
        "name": "去重 scope=type 同类型同摄像头合并、不同类型独立",
        "policy": NotificationPolicy(dedup_window_s=60.0, dedup_scope="type"),
        "now": (2026, 12, 21, 14, 0),
        "steps": [
            {"incident": {"rule_id": "r1", "incident_type": "fall"}, "mono": 0.0,
             "deliver": True, "decision": _decision(group_count=1)},
            {"incident": {"rule_id": "r2", "incident_type": "fall"}, "mono": 1.0,
             "deliver": False,
             "decision": _decision(deliver=False, dedup_skipped=True, group_count=2)},
            {"incident": {"rule_id": "r2", "incident_type": "stranger"}, "mono": 2.0,
             "deliver": True, "decision": _decision(group_count=1)},
        ],
    },
    {
        "name": "去重窗口不同摄像头互不影响",
        "policy": NotificationPolicy(dedup_window_s=60.0, dedup_scope="rule"),
        "now": (2026, 12, 21, 14, 0),
        "steps": [
            {"incident": {"camera_id": "cam1"}, "mono": 0.0, "deliver": True,
             "decision": _decision(group_count=1)},
            {"incident": {"camera_id": "cam2"}, "mono": 1.0, "deliver": True,
             "decision": _decision(group_count=1)},
        ],
    },
]


def make_incident(**kw: Any) -> Incident:
    base: dict[str, Any] = dict(
        camera_id="cam1", rule_id="fall", incident_type="fall",
        severity="warning", title="测试事件",
    )
    base.update(kw)
    return Incident(**base)


def _run_scenario(row: dict[str, Any]) -> list[Incident]:
    """跑完一个场景，返回所有事件；断言发布结果 + 决策证据逐字段相等。"""
    inner = RecordingNotifier()
    clock = {"mono": 0.0}
    policy = row["policy"]
    y, m, d, hh, mm = row["now"]
    pn = PolicyNotifier(
        inner, lambda cid: policy,
        now_fn=lambda: datetime(y, m, d, hh, mm, tzinfo=TZ),
        mono_fn=lambda: clock["mono"],
    )
    incidents: list[Incident] = []
    for step in row["steps"]:
        clock["mono"] = float(step["mono"])
        inc = make_incident(**step["incident"])
        incidents.append(inc)
        before = len(inner.published)
        ok = pn.publish(inc)
        assert ok is step["deliver"], f"{row['name']}: 发布结果应为 {step['deliver']}"
        published_now = len(inner.published) - before
        assert published_now == (1 if step["deliver"] else 0), row["name"]
        got = inc.evidence.get("notify_decision")
        assert got == step["decision"], f"{row['name']}: 决策 {got} != {step['decision']}"
    return incidents


def test_decision_equivalence_table() -> None:
    """全表：拆分后默认引擎的裁决与拆分前语义逐条等价。"""
    for row in SCENARIOS:
        _run_scenario(row)
    print(f"PASS: 通知策略等价表 {len(SCENARIOS)} 个场景全部一致")


def test_summary_window_equivalence() -> None:
    """摘要：窗口结束补发一条同类 N 条摘要，仅补发一次；未开启/单条不补发。"""
    inner = RecordingNotifier()
    clock = {"mono": 0.0}
    pol = NotificationPolicy(dedup_window_s=10.0, dedup_scope="rule", summary_notify=True)
    pn = PolicyNotifier(
        inner, lambda cid: pol,
        now_fn=lambda: datetime(2026, 12, 21, 14, 0, tzinfo=TZ),
        mono_fn=lambda: clock["mono"],
    )
    i1, i2, i3 = make_incident(), make_incident(), make_incident()
    assert pn.publish(i1) is True
    assert pn.publish(i2) is False
    assert pn.publish(i3) is False
    assert len(inner.published) == 1
    clock["mono"] = 10.5
    assert pn.flush_due() == 1
    assert pn.flush_due() == 0
    assert len(inner.published) == 2
    summary = inner.published[1]
    assert summary.incident_type == "notify_summary"
    assert summary.evidence["notify_summary"]["count"] == 3
    assert summary.evidence["notify_summary"]["first_incident_id"] == i1.id
    assert summary.evidence["notify_summary"]["last_incident_id"] == i3.id

    # 未开启摘要：窗口过期也不补发
    inner2 = RecordingNotifier()
    clock2 = {"mono": 0.0}
    pol2 = NotificationPolicy(dedup_window_s=10.0, summary_notify=False)
    pn2 = PolicyNotifier(
        inner2, lambda cid: pol2,
        now_fn=lambda: datetime(2026, 12, 21, 14, 0, tzinfo=TZ),
        mono_fn=lambda: clock2["mono"],
    )
    assert pn2.publish(make_incident()) is True
    assert pn2.publish(make_incident()) is False
    clock2["mono"] = 20.0
    assert pn2.flush_due() == 0
    assert len(inner2.published) == 1
    print("PASS: 摘要窗口补发一次，未开启/单条不补发")


def test_suppressed_count_and_describe_equivalence() -> None:
    """/api/status 依赖的运行态（describe / suppressed_count）与拆分前一致并按天清零。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="00:00", end="23:59")])
    day = {"now": datetime(2026, 12, 21, 10, 0, tzinfo=TZ)}
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=lambda: day["now"])
    assert pn.publish(make_incident()) is False
    assert pn.publish(make_incident()) is False
    assert pn.suppressed_count("cam1") == 2
    desc = pn.describe("cam1")
    assert set(desc) == {
        "configured", "enabled", "quiet_now", "suppressed_today", "dedup_window_s",
    }
    assert desc == {
        "configured": True, "enabled": True, "quiet_now": True,
        "suppressed_today": 2, "dedup_window_s": 0.0,
    }
    day["now"] = datetime(2026, 12, 22, 10, 0, tzinfo=TZ)
    assert pn.suppressed_count("cam1") == 0
    assert pn.describe("cam1")["suppressed_today"] == 0
    # 无策略时 describe 与旧版字段一致
    pn_none = PolicyNotifier(inner, lambda cid: None)
    assert pn_none.describe("cam1") == {
        "configured": False, "enabled": False, "quiet_now": False,
        "suppressed_today": 0, "dedup_window_s": 0.0,
    }
    print("PASS: describe/suppressed_count 运行态等价并按天清零")


def test_engine_protocol_and_exception_fallback() -> None:
    """DefaultNotifyPolicy 满足 NotifyPolicy 协议；引擎异常时降级透传。"""
    engine = DefaultNotifyPolicy()
    assert isinstance(engine, NotifyPolicy)
    assert NotifyDecision(deliver=False, suppressed=True, reason="x").evidence() == {
        "quiet": False, "suppressed": True, "dedup_skipped": False,
        "group_count": 0, "reason": "x",
    }
    assert NotifyDecision().evidence() == {
        "quiet": False, "suppressed": False, "dedup_skipped": False, "group_count": 0,
    }

    class BoomEngine:
        def bind(self, publish: Any) -> None:
            self.publish = publish

        def decide(self, incident: Incident, policy: NotificationPolicy) -> NotifyDecision:
            raise RuntimeError("engine boom")

        def flush_due(self, now_mono: float | None = None) -> int:
            return 0

        def describe(self, camera_id: str, policy: NotificationPolicy) -> dict[str, Any]:
            return {}

        def close(self) -> None:
            pass

    inner = RecordingNotifier()
    pol = NotificationPolicy(enabled=True)
    pn = PolicyNotifier(inner, lambda cid: pol, engine=BoomEngine())
    inc = make_incident()
    assert pn.publish(inc) is True
    assert inner.published == [inc], "策略故障时降级为直接透传"
    assert "notify_decision" not in inc.evidence
    print("PASS: NotifyPolicy 协议可判定 + 引擎异常降级透传")


def main() -> None:
    test_decision_equivalence_table()
    test_summary_window_equivalence()
    test_suppressed_count_and_describe_equivalence()
    test_engine_protocol_and_exception_fallback()
    print("ALL PASS: 通知策略等价表")


if __name__ == "__main__":
    main()
