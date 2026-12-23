"""架构守卫：camwatch 生产代码中的函数/方法不得超过 120 行（不做白名单）。

D4.3 已把 recognize / decide / _step_rule / analyze / _finish_vlm / CameraWorker.__init__
/ build_state / create_app 等巨型函数拆分到 120 行以内；本测试防止后续回退。
"""

from __future__ import annotations

import ast
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = APP_ROOT / "camwatch"
MAX_FUNCTION_LINES = 120


def _function_spans() -> list[tuple[int, str, int, str]]:
    rows: list[tuple[int, str, int, str]] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = node.end_lineno - node.lineno + 1
                rows.append((span, str(path.relative_to(APP_ROOT)), node.lineno, node.name))
    return rows


def test_no_function_exceeds_line_limit() -> None:
    offenders = [
        f"{path}:{line} {name}（{span} 行）"
        for span, path, line, name in _function_spans()
        if span > MAX_FUNCTION_LINES
    ]
    assert not offenders, (
        f"以下函数超过 {MAX_FUNCTION_LINES} 行，请按职责拆分：\n" + "\n".join(offenders)
    )


def test_guard_scans_production_code() -> None:
    spans = _function_spans()
    assert len(spans) > 200, "守卫应扫描全部 camwatch 生产代码"
    names = {name for _span, _path, _line, name in spans}
    # 确认扫描覆盖到本轮拆分的代表性函数
    assert {"recognize", "build_state", "create_app", "analyze"} <= names
