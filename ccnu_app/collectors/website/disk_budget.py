"""为扩采的数据目录、临时导出预留空间。"""

import os
import shutil

from ccnu_app.config import StorageLimits

GIB = 1024 ** 3


def _folder_bytes(folder):
    """使用 os.scandir 递归累计目录字节数，避免 Path.rglob 高开销并跳过瞬时消失文件。"""

    total = 0
    stack = [os.fspath(folder)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


class SpaceLimit(RuntimeError):
    """达到空间预算时结束本轮，已提交的数据仍可打开和续跑。"""


class SpaceCheckError(RuntimeError):
    """持续无法核对浏览器暂存空间，停止该附件批次并保存诊断信息。"""


class DiskBudget:
    # 目录上限包含数据库、导出文件和浏览器暂存。磁盘预留量单独计算。
    def __init__(self, folder, limit=StorageLimits.disk_limit_gib * GIB, reserve=StorageLimits.disk_reserve_gib * GIB):
        self.folder = folder
        self.limit = limit
        self.reserve = reserve

    @classmethod
    def from_config(cls, folder, limits: StorageLimits):
        # 用户配置按 GiB 表达；文件扫描始终用字节。
        return cls(folder, limit=limits.disk_limit_gib * GIB, reserve=limits.disk_reserve_gib * GIB)

    def remaining(self):
        # 浏览器暂存目录也放在数据目录下，和导出文件共用预算。
        used = _folder_bytes(self.folder)
        return min(self.limit - used, shutil.disk_usage(self.folder).free - self.reserve)

    def require(self, extra=0):
        if self.remaining() < extra:
            raise SpaceLimit("达到数据目录预算或磁盘剩余空间下限")

    def protect_database(self, store):
        # MySQL 容量由数据库服务管理。此处仅保护本机导出文件和浏览器暂存目录。
        self.require()
