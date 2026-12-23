"""录像句柄与相对片段路径解析（DB 存相对路径，读取时限制在 clips_dir 内）。"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# --------------------------------------------------------------------------- 句柄
@dataclass
class RecordingHandle:
    rec_id: str
    camera_id: str
    rule_id: str
    trigger_ts: float
    tmp_path: Path
    clip_path: str = ""
    incident_id: str = ""
    bind_ts: float = 0.0
    finished: bool = False
    finalized: bool = False
    cancelled: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


def resolve_clip_path(clips_dir: str | os.PathLike[str], clip_path: str) -> Path | None:
    """把 DB 里的相对 clip_path 解析到 clips_dir 内；非法/越界返回 None。"""
    if not clip_path:
        return None
    try:
        base = Path(clips_dir).resolve()
        target = (base / clip_path).resolve()
        target.relative_to(base)
        return target
    except Exception:  # noqa: BLE001 - 路径异常按不存在处理
        return None
