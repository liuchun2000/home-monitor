"""阶段0 测试基础设施。

目标：让现有 30 个「函数 + main 入口」脚本无需修改即可被 pytest 收集，
同时为阶段1/2 的新测试提供统一 fixture（临时 db、settings、stub 组件、
契约快照）。所有 fixture 都走临时目录/内存 stub，不碰真实摄像头与线上库。

注意：不要在这里设置 CAMWATCH_STUB 等全局环境变量——历史经验表明它会
污染 test_regressions 的断言（见 2026-12-21 工作日志）。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

# 让 pytest 从任意 cwd 运行都能 import camwatch（脚本内各自的 sys.path.insert 保留，
# 是为了 `python tests/test_xxx.py` 直接运行时也能工作，两者不冲突）。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def wait_until(
    predicate: Callable[[], Any],
    timeout: float = 5.0,
    interval: float = 0.02,
) -> Any:
    """轮询等待 predicate() 返回真值；超时返回最后一次的值，由调用方断言。

    替代测试里的「固定 sleep + deadline 轮询」写法：
      - 条件满足立即返回，不白等；
      - 超时仍返回最后一次结果，断言失败时能看到当时的真实状态；
      - 不吞异常：predicate 抛错会直接冒泡暴露问题。
    """
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


def pytest_collection_modifyitems(items: list[Any]) -> None:
    """跳过需要真实外部服务的 live 测试（test_live 带参数，pytest 无法解析 fixture）。"""
    skip_live = pytest.mark.skip(reason="需要真实 MQTT broker，仅 `python tests/test_mqtt_notify.py --live` 手动运行")
    for item in items:
        if item.name == "test_live":
            item.add_marker(skip_live)


# 现有脚本有的在模块 import 期、有的在函数内写 os.environ["CAMWATCH_STUB"]="1"。
# pytest 同进程收集会让这个全局状态 leaking 到别的测试（典型症状：test_d11_token_auth
# 期望 stub=False 却读到 True；单独逐脚本跑则通过）。逐脚本运行时每个进程独立不受影响。
# autouse fixture 在每个测试前后快照/恢复这些变量，保证测试间隔离，且不改动任何旧脚本。
# 测试默认关闭登录鉴权（CAMWATCH_AUTH_ENABLED=0），既有业务用例不受 401 影响；
# 鉴权专项用例（tests/test_auth.py）在 Settings(...) 中显式传 auth_enabled=True 覆盖。
_AUTH_ENV_KEY = "CAMWATCH_AUTH_ENABLED"
_ENV_PREFIX = "CAMWATCH_"

# 本文件在测试模块收集前导入，此时工作目录 .env 尚未被加载。收集阶段某些测试模块
# 会 import camwatch.api.main → 模块级 app = create_app() → Settings.load() →
# _load_dotenv(cwd/.env) 把几十个 CAMWATCH_* 一次性写进 os.environ 并永久泄漏
# （典型症状：CAMWATCH_VLM_MISS_BACKOFF_S=20 让后续「未命中不冷却」用例失败；
# CAMWATCH_STREAM_BUFFER_S=2.0 打开预取队列改变门控节拍）。因此快照全集基线，
# 每个用例前后完整重置，而不是只隔离个别键。
_BASE_CAMWATCH_ENV = {k: v for k, v in os.environ.items() if k.startswith(_ENV_PREFIX)}


def _reset_camwatch_env() -> None:
    for k in list(os.environ):
        if k.startswith(_ENV_PREFIX):
            os.environ.pop(k, None)
    os.environ.update(_BASE_CAMWATCH_ENV)
    os.environ[_AUTH_ENV_KEY] = "0"


@pytest.fixture(autouse=True)
def _isolate_global_env() -> Iterator[None]:
    _reset_camwatch_env()
    try:
        yield
    finally:
        _reset_camwatch_env()


@pytest.fixture
def tmp_env() -> Iterator[tuple[Any, Any, Any]]:
    """返回一个 (settings, db, space) 三元组，全部落在自建临时目录。

    不用 pytest 的 tmp_path：沙箱下其 basetemp 的 mkdir 非幂等，全量运行时会
    因目录已存在报 FileExistsError。tempfile.mkdtemp 每次新建唯一目录，可靠。
    yield 后自动 close db 并清理目录，避免 sqlite 连接与文件泄漏。
    """
    from camwatch.config import Settings
    from camwatch.db import Database
    from camwatch.models import Space

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-contract-"))
    db_path = str(tmp / "test.db")
    settings = Settings(db_path=db_path, evidence_dir=str(tmp / "evidence"))
    db = Database(db_path)
    space = Space(name="测试空间")
    db.save_space(space)
    try:
        yield settings, db, space
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)
