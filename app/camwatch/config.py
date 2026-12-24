"""全局配置：从 .env / 环境变量读取，提供合理默认值。

Settings 由 config_parts/* 的域 mixin 组合而成，本模块聚合为唯一的 Settings 类，
并提供 load()/model_post_init() 与配置读取辅助函数。

各域字段定义在 config_parts/* 中维护、在此处单一聚合，既让每个配置域可独立维护，又保证装配、路由与
插件工厂拿到的都是同一个 Settings 类；环境变量读取辅助函数也从本模块导出，
供外部脚本按统一口径解析 .env 与环境变量。
"""

from __future__ import annotations

import os
import socket  # noqa: F401  # 导出供对 camwatch.config.socket 的引用与 patch
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config_parts._components import ComponentSettings
from .config_parts._core import CoreSettings
from .config_parts._env import (  # noqa: F401  # 供外部从 camwatch.config 导入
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
