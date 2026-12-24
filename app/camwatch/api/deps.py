"""路由依赖注入所需的顶层导入面。

``camwatch.api.state`` 保存 ``AppState``、进程单例与 ``StateDep`` 依赖注解；
``camwatch.api.bootstrap`` 负责装配 ``build_state``。两者分开是为了让 ``state``
只承载状态类型与访问器，由 ``bootstrap`` 集中完成组件构造与注入，避免循环导入。

路由统一从本模块导入 ``StateDep`` / ``AppState`` / ``build_state``，从而只需依赖
一个入口，不直接耦合装配细节。
"""

from __future__ import annotations

from .bootstrap import build_state
from .state import AppState, StateDep, _close_component, get_state, set_state

__all__ = ["AppState", "StateDep", "build_state", "get_state", "set_state", "_close_component"]
