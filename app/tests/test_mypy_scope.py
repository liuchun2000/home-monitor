"""mypy 检查范围（P2-2）：生产代码全量纳入，仅排除 tests；可选重依赖用 override 处理。"""

from __future__ import annotations

import tomllib
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]


def _mypy_cfg() -> dict:
    with (APP_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["tool"]["mypy"]


def test_all_production_packages_are_type_checked() -> None:
    cfg = _mypy_cfg()
    # 只允许排除 tests/；pipeline、vision、streaming、api/routes 等生产目录必须纳入
    assert cfg["exclude"] == ["tests/"]
    assert cfg["warn_unused_ignores"] is True


def test_untyped_optional_dependencies_have_overrides() -> None:
    overrides = _mypy_cfg()["overrides"]
    modules: set[str] = set()
    for item in overrides:
        modules.update(item["module"])
        assert item["ignore_missing_imports"] is True
    assert {"ultralytics.*", "insightface.*", "onnxruntime.*"} <= modules
