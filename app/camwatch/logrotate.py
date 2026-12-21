"""日志文件轮转（rotate）处理器。

在标准库 :class:`RotatingFileHandler` 的“单文件达到 maxBytes 就切分”基础上，
再追加一条“所有日志文件总大小超过上限就删除最老备份”的约束。

文件命名沿用 RotatingFileHandler，最老的一定是序号最大的备份::

    camwatch.log        当前活动文件（最新）
    camwatch.log.1      最近一次轮转
    camwatch.log.2      更早
    ...
    camwatch.log.N      最老的备份（N = backupCount）

清理时机：每次轮转之后、以及 handler 创建时（处理上次遗留的超额备份）。
清理顺序：从最老（序号最大）往新删，始终保留当前活动文件——活动文件写满后
下次轮转自然会被归档，不能中途删除，否则会丢句柄。

约束说明：

* ``backupCount`` 控制的是“备份个数上限”，由父类在轮转时执行，
  故文件总数上限 = backupCount + 1（含活动文件）。
* ``total_max_bytes`` 控制的是“总字节数上限”，由本类在轮转时执行。
  清理发生在轮转边界，两次轮转之间活动文件仍在增长，所以瞬时总大小可能
  短暂超过上限（最多再超一个 maxBytes），属于大小轮转的固有行为。
* ``total_max_bytes`` 应大于 ``maxBytes``；否则活动文件自身就会超过总上限，
  此时只能保留活动文件、无法再压缩总大小。
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from typing import Any


class SizeTotalRotatingFileHandler(RotatingFileHandler):
    """按文件大小轮转，并在总大小超限时删除最老备份的 FileHandler。

    参数与 :class:`RotatingFileHandler` 一致，额外增加 ``total_max_bytes``：
    所有日志文件（活动文件 + 备份）总大小的上限，<=0 表示不按总大小清理。
    """

    def __init__(self, filename: str, total_max_bytes: int = 0, **kwargs: Any) -> None:
        self.total_max_bytes = max(0, int(total_max_bytes))
        super().__init__(filename, **kwargs)
        # 进程启动时先清理上一次运行遗留的超额备份（例如配置改小了上限）。
        self._enforce_total_size()

    def doRollover(self) -> None:
        # 父类先完成：.N 删除 → .N-1..1 顺延 → 活动文件归档为 .1 → 新建活动文件。
        super().doRollover()
        # 再按总大小把最老备份删到上限内。
        self._enforce_total_size()

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _rotation_path(self, index: int) -> str:
        """第 index 个备份的路径（index=0 为当前活动文件）。"""
        base = self.baseFilename if index == 0 else f"{self.baseFilename}.{index}"
        return self.rotation_filename(base)

    def _enforce_total_size(self) -> None:
        """总大小超限时，从最老备份开始删除，直到回到上限内。"""
        if self.total_max_bytes <= 0:
            return

        # 收集当前存在的备份及其大小；序号越大越老。
        backups: list[tuple[int, str, int]] = []
        for i in range(1, self.backupCount + 1):
            path = self._rotation_path(i)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            backups.append((i, path, size))

        total = self._file_size(self._rotation_path(0)) + sum(size for _, _, size in backups)
        if total <= self.total_max_bytes:
            return

        # 先删最老（序号最大）的备份，始终保留活动文件。
        for _, path, size in sorted(backups, key=lambda item: item[0], reverse=True):
            if total <= self.total_max_bytes:
                break
            try:
                os.remove(path)
            except OSError:
                continue
            total -= size

    @staticmethod
    def _file_size(path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
