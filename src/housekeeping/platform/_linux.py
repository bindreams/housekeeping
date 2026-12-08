"""Linux."""

import os
from pathlib import Path

from housekeeping.platform._posix import FdDir


class LinuxDir(FdDir):
    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        """Nothing to do: the kernel's relatime records the next read."""
        return True


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    """Nothing to do, as in LinuxDir.rearm_atime."""
    return True


def open_dir(path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> LinuxDir | None:
    return LinuxDir.at(path, grantable=grantable, seen=seen)


def atime_tracked(path: Path) -> bool:
    return not os.statvfs(path).f_flag & os.ST_NOATIME
