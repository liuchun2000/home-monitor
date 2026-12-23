"""打包元数据与许可文件布局守护测试。"""

from __future__ import annotations

import tomllib
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = APP_DIR.parent


def _pyproject() -> dict:
    return tomllib.loads((APP_DIR / "pyproject.toml").read_text(encoding="utf-8"))


def test_license_files_present_and_synced_with_repo_root() -> None:
    """app/ 打包布局携带 LICENSE/NOTICE，且与仓库根同名文件逐字节一致。"""
    for name in ("LICENSE", "NOTICE"):
        packaged = APP_DIR / name
        assert packaged.is_file() and packaged.stat().st_size > 0, name
        root = REPO_ROOT / name
        if root.is_file():  # 单独分发 app/ 时没有仓库根目录，跳过同步比对
            assert packaged.read_bytes() == root.read_bytes(), f"app/{name} 与仓库根 {name} 不一致"
    assert (APP_DIR / "camwatch" / "py.typed").is_file()


def test_pep639_license_and_urls_metadata() -> None:
    project = _pyproject()["project"]
    assert project["license"] == "AGPL-3.0-only"
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    urls = project["urls"]
    assert urls["Homepage"] == "https://github.com/liuchun2000/home-monitor"
    assert urls["Repository"] == urls["Homepage"]
    assert urls["Issues"] == f"{urls['Homepage']}/issues"
    assert urls["Documentation"].startswith(f"{urls['Homepage']}/blob/")
    assert all(v.startswith("https://") for v in urls.values())


def test_classifiers_match_supported_python_range() -> None:
    project = _pyproject()["project"]
    classifiers = project["classifiers"]
    assert project["requires-python"] == ">=3.11,<3.13"
    assert "Programming Language :: Python :: 3.11" in classifiers
    assert "Programming Language :: Python :: 3.12" in classifiers
    assert "Programming Language :: Python :: 3.13" not in classifiers
    assert "Programming Language :: Python :: 3 :: Only" in classifiers
    # PEP 639：使用 license 表达式后不再使用 License :: 分类器
    assert not any(c.startswith("License ::") for c in classifiers)
    assert len(set(classifiers)) == len(classifiers)
