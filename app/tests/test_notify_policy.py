"""A 组通知策略自测（静默时段 / 去重聚合 / critical 穿透 / 回退透传）。

不需要 broker：用一个记录调用的假 Notifier 作为内层。now/mono 均可注入，
因此跨天窗口、星期匹配、去重窗口都能精确断言，不依赖真实时钟。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.models import Incident, NotificationPolicy, QuietWindow  # noqa: E402
from camwatch.notify import PolicyNotifier  # noqa: E402


class RecordingNotifier:
    """假内层：记录 publish 调用，返回 True。"""

    def __init__(self) -> None:
        self.published: list[Incident] = []

    def publish(self, incident: Incident) -> bool:
        self.published.append(incident)
        return True

    def close(self) -> None:
        pass


def make_incident(**kw: object) -> Incident:
    base = dict(
        camera_id="cam1", rule_id="fall", incident_type="fall",
        severity="warning", title="测试事件",
    )
    base.update(kw)  # type: ignore[arg-type]
    return Incident(**base)  # type: ignore[arg-type]


def fixed_now(y: int, m: int, d: int, hh: int, mm: int):
    """weekday: 2026-12-21 是周一。"""
    tz = ZoneInfo("Asia/Shanghai")
    return lambda: datetime(y, m, d, hh, mm, tzinfo=tz)


def test_no_policy_passthrough() -> None:
    """策略缺失 = 老行为，直接透传，且不写决策。"""
    inner = RecordingNotifier()
    pn = PolicyNotifier(inner, lambda cid: None)
    inc = make_incident()
    assert pn.publish(inc) is True
    assert len(inner.published) == 1
    assert "notify_decision" not in inc.evidence
    print("PASS: 无策略透传，行为同改造前")


def test_disabled_policy_passthrough() -> None:
    inner = RecordingNotifier()
    pol = NotificationPolicy(enabled=False)
    pn = PolicyNotifier(inner, lambda cid: pol)
    assert pn.publish(make_incident()) is True
    assert len(inner.published) == 1
    print("PASS: 策略关闭透传")


def test_quiet_window_suppresses() -> None:
    """静默窗口内普通事件被抑制：不调用内层、记 suppressed、写决策。"""
    inner = RecordingNotifier()
    # 10:00-12:00 每天静默，周一 11:00
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="10:00", end="12:00")])
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 11, 0))
    inc = make_incident()
    assert pn.publish(inc) is False
    assert len(inner.published) == 0
    d = inc.evidence["notify_decision"]
    assert d["quiet"] is True and d["suppressed"] is True
    assert pn.suppressed_count("cam1") == 1
    print("PASS: 静默窗口抑制普通事件，决策写入 evidence")


def test_quiet_window_outside_passes() -> None:
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="10:00", end="12:00")])
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 14, 0))
    inc = make_incident()
    assert pn.publish(inc) is True
    assert len(inner.published) == 1
    assert inc.evidence["notify_decision"]["suppressed"] is False
    print("PASS: 静默窗口外正常放行")


def test_cross_midnight_window() -> None:
    """跨天窗口 22:00-07:00：23:30 与 06:30 命中，12:00 不命中。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="22:00", end="07:00")])
    for hh, expectation in [(23, True), (6, True), (12, False)]:
        pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, hh, 30))
        ok = pn.publish(make_incident())
        assert ok is (not expectation), f"{hh}:30 命中={expectation}"
    print("PASS: 跨天静默窗口判定正确")


def test_days_filter() -> None:
    """days=[0] 仅周一静默；周二(2026-12-22)不静默。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="00:00", end="23:59", days=[0])])
    mon = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 10, 0))
    assert mon.publish(make_incident()) is False  # 周一静默
    tue = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 22, 10, 0))
    assert tue.publish(make_incident()) is True   # 周二放行
    print("PASS: 星期过滤正确")


def test_critical_passthrough() -> None:
    """critical 在 allow_critical 窗口内穿透静默。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[
        QuietWindow(start="22:00", end="07:00", allow_critical=True)
    ])
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 23, 0))
    inc = make_incident(severity="critical")
    assert pn.publish(inc) is True
    assert len(inner.published) == 1
    assert inc.evidence["notify_decision"]["quiet"] is True
    assert inc.evidence["notify_decision"]["suppressed"] is False
    print("PASS: critical 穿透静默")


def test_critical_blocked_when_window_disallows() -> None:
    """窗口 allow_critical=False 时 critical 也被抑制。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[
        QuietWindow(start="22:00", end="07:00", allow_critical=False)
    ])
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 23, 0))
    assert pn.publish(make_incident(severity="critical")) is False
    print("PASS: 窗口禁止穿透时 critical 也被抑制")


def test_suppressed_today_resets_on_new_day() -> None:
    """今日抑制按本地日期清零；旧版是进程累计值，跨天会把累计当今日。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="00:00", end="23:59")])
    clock = {"day": fixed_now(2026, 12, 21, 10, 0)}
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=lambda: clock["day"]())

    assert pn.publish(make_incident()) is False
    assert pn.publish(make_incident()) is False
    assert pn.suppressed_count("cam1") == 2
    assert pn.describe("cam1")["suppressed_today"] == 2

    # 跨到次日：读数和下一次计数都从 0 / 1 重新开始
    clock["day"] = fixed_now(2026, 12, 22, 10, 0)
    assert pn.suppressed_count("cam1") == 0
    assert pn.describe("cam1")["suppressed_today"] == 0
    assert pn.publish(make_incident()) is False
    assert pn.suppressed_count("cam1") == 1
    print("PASS: 今日抑制跨天自动清零")


def test_overlapping_windows_critical_passthrough() -> None:
    """重叠静默窗口：任一窗口 allow_critical=True 即应放行 critical。"""
    inner = RecordingNotifier()
    # 不允许穿透的窗口排在前面，专门触发旧版"第一个命中就 return"的短路
    pol = NotificationPolicy(quiet_windows=[
        QuietWindow(start="00:00", end="07:00", allow_critical=False),
        QuietWindow(start="22:00", end="02:00", allow_critical=True),
    ])
    # 01:00 同时命中两个窗口
    pn = PolicyNotifier(inner, lambda cid: pol, now_fn=fixed_now(2026, 12, 21, 1, 0))
    inc = make_incident(severity="critical")
    assert pn.publish(inc) is True, "重叠窗口任一允许穿透即应放行 critical"
    assert len(inner.published) == 1
    d = inc.evidence["notify_decision"]
    assert d["quiet"] is True and d["suppressed"] is False
    # 普通事件仍被抑制：一个窗口允许穿透不等于无条件放行所有严重级别
    assert pn.publish(make_incident(severity="warning")) is False

    # 两个窗口都不允许时 critical 仍应被抑制（防止 OR 逻辑过度放行）
    pol_deny = NotificationPolicy(quiet_windows=[
        QuietWindow(start="00:00", end="07:00", allow_critical=False),
        QuietWindow(start="22:00", end="02:00", allow_critical=False),
    ])
    pn_deny = PolicyNotifier(inner, lambda cid: pol_deny,
                             now_fn=fixed_now(2026, 12, 21, 1, 0))
    assert pn_deny.publish(make_incident(severity="critical")) is False
    print("PASS: 重叠静默窗口 critical 穿透 + 全部禁止时仍抑制")


def test_dedup_first_passes_rest_skipped() -> None:
    """去重窗口：首条放行、后续抑制，group_count 累计；窗口过后重新放行。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(dedup_window_s=60.0, dedup_scope="rule")
    clock = {"t": 0.0}
    pn = PolicyNotifier(inner, lambda cid: pol,
                        now_fn=fixed_now(2026, 12, 21, 14, 0),
                        mono_fn=lambda: clock["t"])

    i1 = make_incident()
    i2 = make_incident()
    i3 = make_incident()
    assert pn.publish(i1) is True
    assert pn.publish(i2) is False
    assert i2.evidence["notify_decision"]["dedup_skipped"] is True
    assert i2.evidence["notify_decision"]["group_count"] == 2
    assert pn.publish(i3) is False
    assert i3.evidence["notify_decision"]["group_count"] == 3
    assert len(inner.published) == 1

    clock["t"] = 61.0  # 窗口过期
    assert pn.publish(make_incident()) is True
    assert len(inner.published) == 2
    print("PASS: 去重首条放行 + 抑制累计 + 窗口过期重放行")


def test_dedup_scope_separates_rules() -> None:
    """scope=rule 时不同规则的同类事件互不抑制。"""
    inner = RecordingNotifier()
    pol = NotificationPolicy(dedup_window_s=60.0, dedup_scope="rule")
    pn = PolicyNotifier(inner, lambda cid: pol,
                        now_fn=fixed_now(2026, 12, 21, 14, 0), mono_fn=lambda: 0.0)
    assert pn.publish(make_incident(rule_id="fall")) is True
    assert pn.publish(make_incident(rule_id="stranger")) is True
    assert len(inner.published) == 2
    print("PASS: 去重按 scope 隔离不同规则")


def test_decision_db_writeback() -> None:
    """有 db 时决策回写到 DB（鸭子类型：只需 update_incident_notify_decision）。"""
    class FakeDb:
        def __init__(self) -> None:
            self.written: list[dict] = []

        def update_incident_notify_decision(self, iid: str, decision: dict) -> None:
            self.written.append({"id": iid, "decision": decision})

    inner = RecordingNotifier()
    db = FakeDb()
    pol = NotificationPolicy(quiet_windows=[QuietWindow(start="00:00", end="23:59")])
    pn = PolicyNotifier(inner, lambda cid: pol, db=db,
                        now_fn=fixed_now(2026, 12, 21, 10, 0))
    pn.publish(make_incident())
    assert len(db.written) == 1
    assert db.written[0]["decision"]["suppressed"] is True
    print("PASS: 策略决策回写 DB 供评估读取")


def test_api_persist_and_status() -> None:
    """HTTP 集成：PUT 摄像头 notify_policy 持久化；/api/status 返回策略运行态。"""
    import os
    import tempfile
    import time

    os.environ["CAMWATCH_STUB"] = "1"
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app
    from camwatch.config import Settings
    from camwatch.models import PipelineState

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-notify-"))
    settings = Settings(
        db_path=str(tmp / "n.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"), auto_start=True,
        stream_buffer_s=0.0, mqtt_enabled=False,
    )
    state = build_state(settings)
    set_state(state)
    client = TestClient(create_app(settings))

    space = client.post("/api/spaces", json={"name": "客厅", "description": ""}).json()
    cam = client.post(
        "/api/cameras",
        json={"space_id": space["id"], "name": "大门", "source_type": "mediamtx",
              "ingest_path": "cam_a", "rules": [{"rule_id": "fall", "enabled": True}]},
    ).json()
    # 初始无 notify_policy
    assert cam.get("notify_policy") is None, "默认应无摄像头级策略（沿用全局）"
    updated = client.put(
        f"/api/cameras/{cam['id']}",
        json={"notify_policy": {
            "enabled": True,
            "quiet_windows": [{"start": "22:00", "end": "07:00", "days": [], "allow_critical": True}],
            "dedup_window_s": 30, "dedup_scope": "rule", "summary_notify": False,
        }},
    ).json()
    assert updated["notify_policy"]["dedup_window_s"] == 30, "notify_policy 应持久化"
    assert updated["notify_policy"]["quiet_windows"][0]["end"] == "07:00"

    # 非法去重范围应被校验拒绝（400，而不是 500）
    bad = client.put(f"/api/cameras/{cam['id']}", json={"notify_policy": {"dedup_scope": "bogus"}})
    assert bad.status_code == 400, f"非法 dedup_scope 应 400，实际 {bad.status_code}"

    # 等状态出现并检查 notify 字段
    deadline = time.time() + 8
    row = None
    while time.time() < deadline:
        rows = client.get("/api/status").json()
        row = next((r for r in rows if r["camera_id"] == cam["id"]), None)
        if row is not None:
            break
        time.sleep(0.1)
    assert row is not None, "status 应含该摄像头"
    assert row["notify"]["configured"] is True, "应识别到摄像头级策略"
    assert row["notify"]["dedup_window_s"] == 30
    assert set(row["notify"]) >= {"configured", "enabled", "quiet_now", "suppressed_today", "dedup_window_s"}
    client.post(f"/api/cameras/{cam['id']}/stop", json={})
    state.shutdown()
    print("PASS: notify_policy 通过 PUT 持久化，/api/status 暴露策略运行态")


def main() -> None:
    test_no_policy_passthrough()
    test_disabled_policy_passthrough()
    test_quiet_window_suppresses()
    test_quiet_window_outside_passes()
    test_cross_midnight_window()
    test_days_filter()
    test_critical_passthrough()
    test_critical_blocked_when_window_disallows()
    test_suppressed_today_resets_on_new_day()
    test_overlapping_windows_critical_passthrough()
    test_dedup_first_passes_rest_skipped()
    test_dedup_scope_separates_rules()
    test_decision_db_writeback()
    test_api_persist_and_status()
    print("ALL PASS: A 组通知策略")


if __name__ == "__main__":
    main()
