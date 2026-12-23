"""示例通知器：把事件追加写为 JSONL（CAMWATCH_PLUGIN_DEMO_OUT 指定输出文件）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from camwatch.plugins import IncidentView, plugin_config


class JsonlNotifier:
    """演示 Notifier 契约（publish + close）；未设置输出路径时为空操作。"""

    camwatch_contract = "1.1"

    def __init__(self, out_path: str | None = None) -> None:
        # 插件配置统一走命名空间：CAMWATCH_PLUGIN_DEMO_OUT → plugin_config("demo").get("out")
        self.out_path = out_path or plugin_config("demo").get("out", "")
        self.closed = 0

    def publish(self, incident: IncidentView) -> bool:
        if not self.out_path:
            return True
        path = Path(self.out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(incident, dict):
            row = incident
        elif hasattr(incident, "model_dump"):
            # 宿主传入完整 Incident；只读视图只承诺核心字段，完整序列化需向下转型。
            row = cast(Any, incident).model_dump(mode="json")
        else:
            row = {"incident": str(incident)}
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True

    def close(self) -> None:
        self.closed += 1
