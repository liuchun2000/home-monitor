"""日志 rotate 自测（无 pytest 插件，按项目惯例直接 python tests/test_log_rotate.py）。

覆盖：
- 单文件达到 maxBytes 后切分为 .1/.2/...，备份数不超过 backupCount；
- 所有日志文件总大小超过 total_max_bytes 后删除最老备份；
- handler 创建时清理上次遗留的超额备份；
- configure_logging 按配置装配 rotate handler / 普通 FileHandler；
- Settings 中 rotate 配置项有合理默认值。
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.main import configure_logging  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.logrotate import SizeTotalRotatingFileHandler  # noqa: E402


def _record(msg: str) -> logging.LogRecord:
    return logging.LogRecord("test", logging.INFO, __file__, 1, msg, (), None)


def _write(handler: logging.Handler, n: int, payload: str = "x" * 30) -> None:
    for i in range(n):
        handler.emit(_record(f"{i:02d} {payload}"))
    handler.flush()


def _all_files(log: Path) -> list[Path]:
    return sorted(log.parent.glob(log.name + "*"))


def _total_size(files: list[Path]) -> int:
    return sum(p.stat().st_size for p in files)


def test_rotate_by_size_and_backup_count() -> None:
    """单文件超 maxBytes 切分；备份数被 backupCount 卡住，最老的 .4 被删。"""
    with tempfile.TemporaryDirectory() as td:
        log = Path(td) / "camwatch.log"
        h = SizeTotalRotatingFileHandler(
            str(log), maxBytes=100, backupCount=3, total_max_bytes=0, encoding="utf-8"
        )
        try:
            _write(h, 40)
            assert log.exists(), "活动日志文件应存在"
            assert (log.parent / "camwatch.log.1").exists(), "应有最近备份 .1"
            assert (log.parent / "camwatch.log.2").exists(), "应有备份 .2"
            assert (log.parent / "camwatch.log.3").exists(), "应有备份 .3"
            assert not (log.parent / "camwatch.log.4").exists(), "超过 backupCount 的最老备份应被删除"
            assert len(_all_files(log)) == 4, _all_files(log)
            print("PASS: 按大小切分 + backupCount 上限（活动+.1+.2+.3）")
        finally:
            h.close()


def test_rotate_by_total_size() -> None:
    """总大小超过上限后删除最老备份，文件总数也远小于 backupCount。"""
    with tempfile.TemporaryDirectory() as td:
        log = Path(td) / "camwatch.log"
        h = SizeTotalRotatingFileHandler(
            str(log), maxBytes=100, backupCount=10, total_max_bytes=200, encoding="utf-8"
        )
        try:
            _write(h, 120)
            files = _all_files(log)
            total = _total_size(files)
            # 清理发生在轮转边界；之后活动文件最多再长一个 maxBytes。
            assert total <= 200 + 100, (total, files)
            assert len(files) < 8, files  # 未清理的话会是 11 个
            assert (log.parent / "camwatch.log.1").exists(), "最近的备份应保留"
            print(f"PASS: 总大小上限清理（总 {total} 字节，保留 {len(files)} 个文件）")
        finally:
            h.close()


def test_init_cleans_leftover_backups() -> None:
    """handler 创建时清理上次遗留的超额备份。"""
    with tempfile.TemporaryDirectory() as td:
        log = Path(td) / "camwatch.log"
        log.write_text("x" * 50, encoding="utf-8")
        for i in range(1, 6):
            (log.parent / f"camwatch.log.{i}").write_text("y" * 50, encoding="utf-8")

        # 总上限 120：活动 50 + 备份 50 = 100 尚可，再留一个备份就 150 超限。
        h = SizeTotalRotatingFileHandler(
            str(log), maxBytes=100, backupCount=5, total_max_bytes=120, encoding="utf-8"
        )
        try:
            assert log.exists(), "活动文件不能被删"
            remaining = [p for p in _all_files(log) if p != log]
            assert len(remaining) <= 1, remaining
            print("PASS: 启动时清理遗留的超额备份")
        finally:
            h.close()


def test_configure_logging_wiring() -> None:
    """装配：log_max_bytes>0 用 rotate handler，<=0 退回普通 FileHandler。"""
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    root.handlers = []
    try:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "camwatch.log"
            s = Settings(
                log_file=str(log),
                log_max_bytes=1000,
                log_backup_count=2,
                log_total_max_bytes=3000,
            )
            configure_logging(s)
            rotators = [h for h in root.handlers if isinstance(h, SizeTotalRotatingFileHandler)]
            assert len(rotators) == 1, root.handlers
            assert rotators[0].maxBytes == 1000
            assert rotators[0].backupCount == 2
            assert rotators[0].total_max_bytes == 3000

            for h in root.handlers:
                h.close()
            root.handlers = []

            s2 = Settings(log_file=str(log), log_max_bytes=0)
            configure_logging(s2)
            assert any(
                isinstance(h, logging.FileHandler)
                and not isinstance(h, SizeTotalRotatingFileHandler)
                for h in root.handlers
            ), root.handlers
            print("PASS: configure_logging 按配置装配 rotate / 普通 FileHandler")
    finally:
        for h in root.handlers:
            h.close()
        root.handlers = saved_handlers
        root.setLevel(saved_level)


def test_settings_defaults() -> None:
    """新增的 rotate 配置项有合理默认值，且可被环境变量覆盖。"""
    s = Settings()
    assert s.log_max_bytes == int(os.getenv("CAMWATCH_LOG_MAX_BYTES", str(10 * 1024 * 1024)))
    assert s.log_backup_count == int(os.getenv("CAMWATCH_LOG_BACKUP_COUNT", "5"))
    assert s.log_total_max_bytes == int(
        os.getenv("CAMWATCH_LOG_TOTAL_MAX_BYTES", str(50 * 1024 * 1024))
    )
    assert s.log_max_bytes > 0
    print("PASS: Settings rotate 默认值")


if __name__ == "__main__":
    test_rotate_by_size_and_backup_count()
    test_rotate_by_total_size()
    test_init_cleans_leftover_backups()
    test_configure_logging_wiring()
    test_settings_defaults()
    print("ALL PASS: test_log_rotate")
