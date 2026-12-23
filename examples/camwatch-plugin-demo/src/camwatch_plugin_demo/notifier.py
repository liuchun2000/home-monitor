"""示例通知器：把事件追加写为 JSONL（DEMO_PLUGIN_OUT 指定输出文件）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class JsonlNotifier:
    """演示 Notifier 契约（publish + close）；未设置 DEMO_PLUGIN_OUT 时为空操作。"""

    camwatch_contract = "1.1"

    def __init__(self, out_path: str | None = None) -> None:
        self.out_path = out_path or os.getenv("DEMO_PLUGIN_OUT", "")
        self.closed = 0

    def publish(self, incident: Any) -> bool:
        if not self.out_path:
            return True
        path = Path(self.out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(incident, dict):
            row = incident
        elif hasattr(incident, "model_dump"):
            row = incident.model_dump(mode="json")
        else:
            row = {"incident": str(incident)}
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True

    def close(self) -> None:
        self.closed += 1
