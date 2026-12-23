"""覆盖率门禁一致性（P2-1）：配置、依赖锁定、CI 阈值与文档基线需互相一致，防止只改一处。"""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = REPO_ROOT / "app"

# CI 门禁阈值（%）：当前基线 79.1%–79.9%（线程时序抖动），阈值略低于基线下限，只拦回退、不要求新代码追高
MIN_COVERAGE = 79
BASELINE_TEXT = "79.1%–79.9%"


def _pyproject() -> dict:
    with (APP_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def test_coverage_config_is_branch_aware() -> None:
    cfg = _pyproject()["tool"]["coverage"]
    run = cfg["run"]
    assert run["source"] == ["camwatch"]
    assert run["branch"] is True
    assert any("web" in pattern for pattern in run["omit"])
    report = cfg["report"]
    assert report["precision"] == 1
    assert "pragma: no cover" in report["exclude_also"]


def test_coverage_dependencies_are_pinned_everywhere() -> None:
    dev_deps = _pyproject()["project"]["optional-dependencies"]["dev"]
    req_dev = (APP_ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    for name in ("pytest-cov", "coverage"):
        assert any(dep.startswith(f"{name}==") for dep in dev_deps), name
        assert any(line.startswith(f"{name}==") for line in req_dev.splitlines()), name
    # 运行时依赖不应混入测试工具
    runtime = _pyproject()["project"]["dependencies"]
    assert not any(dep.startswith(("pytest-cov", "coverage")) for dep in runtime)


def test_ci_gate_and_docs_baseline_match() -> None:
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "--cov" in ci
    assert f"--cov-fail-under={MIN_COVERAGE}" in ci
    for doc_name in ("OVERVIEW_AND_DEPLOY.md", "README.md"):
        doc = (APP_ROOT / "docs" / doc_name if doc_name != "README.md" else APP_ROOT / "README.md").read_text(
            encoding="utf-8"
        )
        assert f"--cov-fail-under={MIN_COVERAGE}" in doc, doc_name
    overview = (APP_ROOT / "docs" / "OVERVIEW_AND_DEPLOY.md").read_text(encoding="utf-8")
    assert BASELINE_TEXT in overview
