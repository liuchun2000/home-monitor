"""P1-5 状态依赖与 deps 拆分验收：state / bootstrap 分层 + StateDep 路由依赖。

覆盖：
  1. ``camwatch.api.deps`` 仅为 re-export：与 state / bootstrap 为同一对象；
  2. state 与 bootstrap 分层：state 不在模块导入期依赖 bootstrap（懒加载），
     路由模块不含 ``get_state()`` 调用、统一使用 ``StateDep`` 依赖；
  3. ``StateDep`` 由 FastAPI 注入同一进程单例（路由挂载 get_state 依赖）；
  4. get_state 懒装配路径：set_state(None) 后首次访问委托 bootstrap.build_state。

运行：
    cd app && .venv/bin/python -m pytest tests/test_state_dep.py -q
"""
from __future__ import annotations

import inspect
import os
import re
import sys
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api import bootstrap, deps, state  # noqa: E402

ROUTES_DIR = Path(__file__).resolve().parents[1] / "camwatch" / "api" / "routes"


def test_deps_is_reexport_only() -> None:
    assert deps.AppState is state.AppState
    assert deps.StateDep is state.StateDep
    assert deps.get_state is state.get_state
    assert deps.set_state is state.set_state
    assert deps.build_state is bootstrap.build_state
    assert deps._close_component is state._close_component


def test_state_module_lazy_bootstrap_import() -> None:
    """state 模块导入期不拉起 bootstrap（避免仅需状态类型时加载视觉/管道依赖）。"""
    src = inspect.getsource(state)
    # 只允许函数体内的懒加载（缩进 8 空格），不允许模块顶层 from .bootstrap import
    top_level = [
        ln for ln in src.splitlines()
        if re.match(r"^from \.bootstrap import|^import .*bootstrap", ln)
    ]
    assert not top_level, f"state.py 顶层不应导入 bootstrap: {top_level}"
    assert "from .bootstrap import build_state" in src
    # bootstrap 导入 state 的 AppState / _close_component，模块级不互相循环
    assert "bootstrap" not in vars(state)


def test_routes_use_state_dep_not_get_state() -> None:
    """全部路由文件不直接调用 get_state()，统一通过 StateDep 参数注入。"""
    offenders: list[str] = []
    for path in sorted(ROUTES_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        # 注释/文档字符串里提到 get_state 不算（只检查调用形式）
        if re.search(r"(?<![\w.])get_state\(\)", text):
            offenders.append(path.name)
    assert not offenders, f"以下路由仍直接调用 get_state(): {offenders}"

    # 63 处历史调用点均已迁移为 StateDep 参数：抽查若干代表性路由含依赖参数
    for name in ("spaces.py", "rules.py", "cameras.py", "incidents.py", "faces.py", "system.py", "auth.py"):
        text = (ROUTES_DIR / name).read_text(encoding="utf-8")
        assert re.search(r"from \.\.state import .*\bStateDep\b", text), name
        assert "st: StateDep" in text, name
    # 无状态路由（不读写 AppState）保持零参数
    for name in ("plugins.py",):
        text = (ROUTES_DIR / name).read_text(encoding="utf-8")
        assert "StateDep" not in text, name


def test_routes_registered_with_get_state_dependency() -> None:
    """FastAPI 依赖图：带状态的端点挂载 get_state 依赖，且不新增请求参数。"""
    from camwatch.api.routes import router

    with_dep = 0
    for route in router.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        names = {d.call.__name__ for d in dependant.dependencies if d.call is not None}
        if "get_state" in names:
            with_dep += 1
            # StateDep 是依赖注入，不应出现在 OpenAPI 查询参数里
            assert all(p.name != "st" for p in dependant.query_params), route.path
    assert with_dep >= 50, f"应有多数端点注入 get_state 依赖，实际 {with_dep}"


def test_get_state_lazy_build_delegates_to_bootstrap(monkeypatch) -> None:
    sentinel = object()
    monkeypatch.setattr(bootstrap, "build_state", lambda settings=None: sentinel)
    state.set_state(None)
    try:
        assert state.get_state() is sentinel
        assert state.get_state() is sentinel, "二次访问应复用单例，不重复装配"
    finally:
        state.set_state(None)


def main() -> None:
    test_deps_is_reexport_only()
    test_state_module_lazy_bootstrap_import()
    test_routes_use_state_dep_not_get_state()
    test_routes_registered_with_get_state_dependency()
    print("ALL PASS: StateDep 与 deps 拆分")


if __name__ == "__main__":
    main()
