"""全局配置：从 .env / 环境变量读取，提供合理默认值。

Settings 按域拆为 config_parts/* 的 mixin，本模块聚合为唯一 Settings 类并保留
load()/model_post_init() 与全部历史导出符号（外部只需 from camwatch.config import Settings）。
"""

from __future__ import annotations

import os
import socket  # noqa: F401  # 兼容 test_onvif 等对 camwatch.config.socket 的 patch
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config_parts._components import ComponentSettings
from .config_parts._core import CoreSettings
from .config_parts._env import (  # noqa: F401  # 历史导出保持一致
    _env_bool,
    _env_float,
    _env_int,
    _env_str,
    _load_dotenv,
    detect_local_network,
)
from .config_parts._ha import HaSettings
from .config_parts._media import MediaSettings
from .config_parts._notify import NotifySettings
from .config_parts._pets import PetsSettings
from .config_parts._pipeline import PipelineSettings
from .config_parts._sensors import SensorsSettings
from .config_parts._service import ServiceSettings
from .config_parts._vision import VisionSettings
from .config_parts._vlm import VlmSettings
from .config_parts._zones import ZonesSettings
from .timeutil import configure_timezone

if TYPE_CHECKING:
    from .plugins.config import PluginConfig


class Settings(
    CoreSettings,
    MediaSettings,
    VisionSettings,
    VlmSettings,
    PipelineSettings,
    NotifySettings,
    ServiceSettings,
    ComponentSettings,
    PetsSettings,
    ZonesSettings,
    SensorsSettings,
    HaSettings,
):
    """聚合全部配置域；字段定义见 config_parts/ 对应 mixin。"""

    def model_post_init(self, __context: Any) -> None:
        """Settings 一构造就固化全局时区，避免 only-load 路径遗漏（测试直接实例化也要生效）。"""
        configure_timezone(self.timezone)

    def plugin(self, name: str) -> "PluginConfig":
        """返回插件的配置命名空间（``CAMWATCH_PLUGIN_<NAME>_<KEY>``）。

        等价于 ``camwatch.plugins.plugin_config(name)``；此处延迟导入，避免
        ``camwatch.plugins`` ←→ ``camwatch.config`` 的循环导入。
        """
        from .plugins.config import PluginConfig

        return PluginConfig(name)

    @classmethod
    def load(cls, env_file: str | os.PathLike[str] | None = None) -> "Settings":
        env_path = Path(env_file) if env_file else Path.cwd() / ".env"
        _load_dotenv(env_path)
        s = cls()
        # 确保数据目录存在
        dirs = [os.path.dirname(s.db_path), s.evidence_dir, s.face_dir, s.clips_dir]
        if s.log_file:
            dirs.append(os.path.dirname(s.log_file))
        for d in dirs:
            if d:
                Path(d).mkdir(parents=True, exist_ok=True)
        return s
