"""macOS."""

import ctypes
import errno
import os
from collections.abc import Callable
from pathlib import Path

from housekeeping.platform._posix import FdDir

_AT_FDCWD = -2
_UTIME_OMIT = -2
_AT_SYMLINK_NOFOLLOW = 0x20
MNT_NOATIME = 0x10000000
_NS = 1_000_000_000
_UNRESETTABLE = (errno.EPERM, errno.EACCES, errno.EROFS)


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _Statfs(ctypes.Structure):
    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


_libc = ctypes.CDLL(None, use_errno=True)
_utimensat = _libc.utimensat
_utimensat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(_Timespec), ctypes.c_int]
_futimens = _libc.futimens
_futimens.argtypes = [ctypes.c_int, ctypes.POINTER(_Timespec)]
_statfs = getattr(_libc, "statfs$INODE64", None) or _libc.statfs  # Intel macs: 64-bit inodes
_statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Statfs)]


class MacDir(FdDir):
    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        return _rearm(info, lambda atime_ns: set_atime(name, atime_ns, dir_fd=self.fd))


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    """Dir.rearm_atime for a file reached by its path. A link is not followed."""
    return _rearm(info, lambda atime_ns: set_atime(path, atime_ns))


def _rearm(info: os.stat_result, set_to: Callable[[int], None]) -> bool:
    """Lower the atime one second below the mtime, so that APFS records the next read."""
    if info.st_atime_ns < info.st_mtime_ns:
        return True
    if info.st_mtime_ns <= 0:
        return False  # APFS never updates a negative or zero atime on a read
    try:
        set_to(max(0, info.st_mtime_ns - _NS))
    except OSError as exc:
        if exc.errno not in _UNRESETTABLE:
            raise
        return False
    return True


def open_dir(path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> MacDir | None:
    return MacDir.at(path, grantable=grantable, seen=seen)


def atime_tracked(path: Path) -> bool:
    return not _statfs_flags(path) & MNT_NOATIME


def set_atime(path: Path | str, atime_ns: int, dir_fd: int | None = None) -> None:
    """Set the atime of a file. Leave its mtime and ctime."""
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    where = _AT_FDCWD if dir_fd is None else dir_fd
    if _utimensat(where, os.fsencode(path), times, _AT_SYMLINK_NOFOLLOW) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))


def set_atime_fd(fd: int, atime_ns: int) -> None:
    """Set the atime of an open file. Leave its mtime and ctime."""
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    if _futimens(fd, times) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _statfs_flags(path: Path) -> int:
    buffer = _Statfs()
    if _statfs(os.fsencode(path), ctypes.byref(buffer)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))
    return buffer.f_flags
