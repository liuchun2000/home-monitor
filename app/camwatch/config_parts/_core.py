"""核心存储配置：时区与数据目录。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_str


class CoreSettings(BaseModel):
    # 时区：所有墙上时间（事件发生时间、created_at/updated_at 等）按此时区显示，
    # 存储为带偏移的 ISO 8601。默认 Asia/Shanghai，可用 CAMWATCH_TIMEZONE 覆盖。
    timezone: str = Field(default_factory=lambda: os.getenv("CAMWATCH_TIMEZONE", "Asia/Shanghai"))

    # 存储
    db_path: str = Field(default_factory=lambda: os.getenv("CAMWATCH_DB", "data/camwatch.db"))
    evidence_dir: str = Field(default_factory=lambda: os.getenv("CAMWATCH_EVIDENCE_DIR", "data/evidence"))
    # D1 存储后端选择：当前内置仅 sqlite；未知值启动/--check 显式报错，不静默降级
    storage_backend: str = Field(
        default_factory=lambda: _env_str("CAMWATCH_STORAGE_BACKEND", "sqlite")
    )
