"""兼容入口：应用状态与装配的 re-export。

拆分后：``camwatch.api.state`` 持有 ``AppState`` / 单例 / ``StateDep``，
``camwatch.api.bootstrap`` 负责 ``build_state`` 装配。新代码请直接从 ``..state``
导入 ``StateDep`` / ``AppState``，从 ``..bootstrap`` 导入 ``build_state``。
"""

from __future__ import annotations

from .bootstrap import build_state
from .state import AppState, StateDep, _close_component, get_state, set_state

__all__ = ["AppState", "StateDep", "build_state", "get_state", "set_state", "_close_component"]
