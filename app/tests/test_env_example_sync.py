"""配置漂移防回归：代码读取的 CAMWATCH_* 环境变量与 .env.example 必须同步。

背景：`.env.example` 是用户部署时唯一能看到的配置清单。历史上出现过代码新增了
`CAMWATCH_*` 读取却忘了补示例（或示例里留了已废弃的键）的情况，只能靠人工比对。
这里用静态扫描把两个方向都卡住：

1. 代码（`camwatch/**/*.py`）里读到的每个 `CAMWATCH_*` 键，必须在 `.env.example`
   里出现（`KEY=...` 或注释形式 `# KEY=...` 都算，后者是示例文件常用的默认值写法）；
2. `.env.example` 里声明的每个键，必须在仓库某处被真正消费（Python 读取、shell 脚本
   或 deploy 配置），避免留下失效文档。

注意：本测试纯静态扫描文本，不 import camwatch、不读真实环境变量。
"""
from __future__ import annotations

import re
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = APP_ROOT / ".env.example"
CODE_DIR = APP_ROOT / "camwatch"

# 代码里所有读取环境变量的调用形式：
#   os.getenv("CAMWATCH_X", ...) / os.environ.get("CAMWATCH_X") / os.environ["CAMWATCH_X"]
#   _env_str/_env_int/_env_float/_env_bool("CAMWATCH_X", ...)（config_parts 的统一入口）
_READ_RE = re.compile(
    r"""(?:os\.getenv|os\.environ\.get|_env_str|_env_int|_env_float|_env_bool)\(\s*['"](CAMWATCH_[A-Z0-9_]+)['"]"""
    r"""|os\.environ\[\s*['"](CAMWATCH_[A-Z0-9_]+)['"]\s*\]"""
)
# .env.example 中的键定义：允许 `KEY=...` 与 `# KEY=...`（注释掉的默认值示例）
_EXAMPLE_KEY_RE = re.compile(r"^\s*#?\s*(CAMWATCH_[A-Z0-9_]+)\s*=", re.MULTILINE)


def _code_reads() -> dict[str, list[str]]:
    """返回 {环境变量名: [读取它的源文件相对路径, ...]}。"""
    reads: dict[str, set[str]] = {}
    for path in sorted(CODE_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in _READ_RE.finditer(text):
            key = m.group(1) or m.group(2)
            reads.setdefault(key, set()).add(str(path.relative_to(APP_ROOT)))
    return {k: sorted(v) for k, v in reads.items()}


def _example_keys() -> list[str]:
    return _EXAMPLE_KEY_RE.findall(ENV_EXAMPLE.read_text(encoding="utf-8"))


def test_env_example_exists():
    assert ENV_EXAMPLE.is_file(), f"缺少 .env.example: {ENV_EXAMPLE}"
    assert _example_keys(), ".env.example 里没有解析到任何 CAMWATCH_* 键，检查文件格式"


def test_code_reads_documented_in_env_example():
    """代码读到的每个 CAMWATCH_* 键都必须在 .env.example 里有条目。"""
    reads = _code_reads()
    assert reads, "没有在 camwatch/ 下扫描到任何 CAMWATCH_* 读取，检查 _READ_RE 是否失效"

    documented = set(_example_keys())
    missing = sorted(set(reads) - documented)
    detail = "\n".join(f"  - {k}: {', '.join(reads[k])}" for k in missing)
    assert not missing, (
        f".env.example 缺少 {len(missing)} 个代码正在读取的配置项，请补上（含默认值/说明）：\n{detail}"
    )


def test_env_example_keys_are_consumed():
    """反向检查：.env.example 里的键不应是没人消费的僵尸项。"""
    documented = set(_example_keys())

    # 消费面 = Python 代码 + shell 脚本 + deploy 配置（docs 里的示例提及不算消费）
    consumed: set[str] = set(_code_reads())
    surfaces: list[Path] = []
    surfaces += sorted((APP_ROOT / "scripts").glob("*.sh")) if (APP_ROOT / "scripts").is_dir() else []
    deploy_dir = APP_ROOT / "deploy"
    if deploy_dir.is_dir():
        for p in sorted(deploy_dir.rglob("*")):
            if p.is_file() and p.name != ".env.example":
                surfaces.append(p)
    for p in surfaces:
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        consumed.update(re.findall(r"CAMWATCH_[A-Z0-9_]+", text))

    stale = sorted(documented - consumed)
    assert not stale, (
        f".env.example 里有 {len(stale)} 个键在 camwatch/、scripts/、deploy/ 中都没有被消费，"
        f"请确认是否已废弃并清理：\n  - " + "\n  - ".join(stale)
    )


def test_env_example_has_no_duplicate_keys():
    """同一个键不要在 .env.example 里定义多次（含注释形式），避免示例自相矛盾。"""
    keys = _example_keys()
    seen: set[str] = set()
    dups: list[str] = []
    for k in keys:
        if k in seen and k not in dups:
            dups.append(k)
        seen.add(k)
    assert not dups, f".env.example 存在重复定义的键: {dups}"
