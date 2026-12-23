"""覆盖率门禁一致性（P2-1）：配置、依赖锁定、CI 阈值与文档基线需互相一致，防止只改一处。"""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = REPO_ROOT / "app"

# CI 门禁阈值（%）：当前基线 90.9%（分支覆盖统计，线程时序小幅抖动），阈值低于基线约 1.9 个百分点，只拦回退、不要求新代码追高
MIN_COVERAGE = 89
BASELINE_TEXT = "90.9%"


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


def _lock_pins(name: str) -> dict[str, str]:
    """解析 uv 生成的带 hash 锁文件，返回 {规范化包名: 版本}。"""
    pins: dict[str, str] = {}
    for line in (APP_ROOT / name).read_text(encoding="utf-8").splitlines():
        if "==" not in line or line.startswith(("#", " ", "-")):
            continue
        pkg, rest = line.split("==", 1)
        pins[pkg.strip().lower()] = rest.split()[0]
    return pins


def test_coverage_dependencies_declared_as_ranges_and_locked() -> None:
    """pyproject 用兼容范围声明（不 == 钉死，便于与第三方插件共享环境），确定性由锁文件承担。"""
    project = _pyproject()["project"]
    dev_deps = project["optional-dependencies"]["dev"]
    dev_requirements = {Requirement(dep).name.lower(): Requirement(dep) for dep in dev_deps}
    req_dev = _lock_pins("requirements-dev.lock")
    for name in ("pytest-cov", "coverage"):
        req = dev_requirements[name]
        assert any(s.operator == ">=" for s in req.specifier), f"{name} 应有下限: {req}"
        assert any(s.operator == "<" for s in req.specifier), f"{name} 应有兼容上限: {req}"
        assert name in req_dev and req_dev[name] in req.specifier, f"{name} 锁版本不在声明范围内"
    # 所有声明依赖都应是范围（含下限、不含 ==）；运行时依赖不应混入测试工具
    for dep in project["dependencies"] + dev_deps:
        req = Requirement(dep)
        assert "==" not in str(req.specifier), f"pyproject 不应精确钉版: {dep}"
        assert any(s.operator == ">=" for s in req.specifier), f"缺少下限: {dep}"
    runtime = project["dependencies"]
    assert not any(dep.startswith(("pytest-cov", "coverage")) for dep in runtime)


def test_locks_cover_pyproject_with_hashes() -> None:
    """锁文件由 pyproject.toml 派生：每个声明依赖在锁中有确定版本与 hash 且落在声明范围内，运行时锁不含开发/重依赖工具。"""
    project = _pyproject()["project"]
    dev_pins = _lock_pins("requirements-dev.lock")
    runtime_pins = _lock_pins("requirements-runtime.lock")

    for dep in project["dependencies"] + project["optional-dependencies"]["dev"]:
        req = Requirement(dep)
        name = req.name.lower()
        locked = dev_pins.get(name)
        assert locked is not None, f"requirements-dev.lock 缺 {name}"
        assert locked in req.specifier, f"{name}=={locked} 不满足 pyproject 声明 {req.specifier}"
    for dep in project["dependencies"]:
        req = Requirement(dep)
        name = req.name.lower()
        locked = runtime_pins.get(name)
        assert locked is not None, f"requirements-runtime.lock 缺 {name}"
        assert locked in req.specifier, f"{name}=={locked} 不满足 pyproject 声明 {req.specifier}"

    for tool in ("pytest", "pytest-cov", "coverage", "ruff", "mypy", "ultralytics", "torch"):
        assert tool not in runtime_pins, f"requirements-runtime.lock 不应包含 {tool}"

    for lock in ("requirements-dev.lock", "requirements-runtime.lock"):
        text = (APP_ROOT / lock).read_text(encoding="utf-8")
        assert "--hash=sha256:" in text, f"{lock} 缺少 hash"
        assert "bash scripts/update_locks.sh" in text, f"{lock} 缺少生成命令头"
    assert (APP_ROOT / "scripts" / "update_locks.sh").is_file()


def test_ci_uses_hash_locked_dev_requirements() -> None:
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pip install --require-hashes -r app/requirements-dev.lock" in ci
    assert "scripts/update_locks.sh --check" in ci
    assert "requirements-dev.txt" not in ci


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
