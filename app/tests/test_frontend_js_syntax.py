"""前端 ES module 语法校验（P2-5）：CI 通过 scripts/check_js.sh 把关，本用例保证本地同样可回归。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = APP_ROOT / "camwatch" / "web" / "static"


def _js_files() -> list[Path]:
    return sorted(p for p in STATIC_DIR.rglob("*.js") if "vendor" not in p.parts)


def test_static_js_files_exist() -> None:
    files = _js_files()
    assert len(files) >= 15, f"前端模块数量异常: {len(files)}"
    assert any(p.name == "app.js" for p in files)


def test_entrypoint_script_present() -> None:
    assert (APP_ROOT / "scripts" / "check_js.sh").is_file()


def test_static_js_syntax() -> None:
    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("本机未安装 node，跳过前端语法检查（CI 会执行 scripts/check_js.sh）")
    broken: list[str] = []
    for path in _js_files():
        proc = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=path.read_bytes(),
            capture_output=True,
        )
        if proc.returncode != 0:
            broken.append(f"{path.relative_to(APP_ROOT)}: {proc.stderr.decode(errors='replace')[:300]}")
    assert not broken, "JS 语法错误:\n" + "\n".join(broken)
