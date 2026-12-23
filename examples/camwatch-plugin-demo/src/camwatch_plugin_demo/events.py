"""示例事件订阅器（entry point 组 ``camwatch.events``：``incident.demo``）。

事件落库并经宿主 ``PolicyNotifier`` 处理（默认优先级 100）后，事件总线按优先级调用
``on_incident(incident)``；订阅者默认 ``camwatch_priority = 0`` 因此排在通知策略之后。
设置 ``CAMWATCH_PLUGIN_DEMO_EVENTS_OUT`` 时把事件追加写为 JSONL，未设置时为空操作。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from camwatch.plugins import IncidentView, plugin_config

# 契约声明可写在模块上（本示例）或 handler 上（handler 优先）；
# camwatch_contract 需 <= 宿主 CONTRACT_VERSION 且主版本一致，否则被跳过并记入 event_errors。
camwatch_contract = "1.1"

# 可选：整数优先级，默认 0（宿主 PolicyNotifier 为 100，数值越大越先执行）
camwatch_priority = 0


def on_incident(incident: IncidentView) -> None:
    """示例处理器：把收到的事件追加写入 CAMWATCH_PLUGIN_DEMO_EVENTS_OUT 指定的 JSONL。"""
    out = plugin_config("demo").get("events_out", "")
    if not out:
        return
    if isinstance(incident, dict):
        row = incident
    elif hasattr(incident, "model_dump"):
        # 宿主传入完整 Incident；只读视图仅承诺核心字段，完整序列化需向下转型。
        row = cast(Any, incident).model_dump(mode="json")
    else:
        row = {"id": getattr(incident, "id", "")}
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")
