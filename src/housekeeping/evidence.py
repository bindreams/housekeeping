"""Find when a unit was last used, and re-arm macOS atime so the next read shows."""

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from housekeeping import log

# These values are for macOS.
_AT_FDCWD = -2
_UTIME_OMIT = -2
_AT_SYMLINK_NOFOLLOW = 0x20
MNT_NOATIME = 0x10000000
_NS = 1_000_000_000
_UNRESETTABLE = (errno.EPERM, errno.EACCES, errno.EROFS)
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass(frozen=True)
class Seen:
    last_used: float | None
    size: int
    atime_tracked: bool  # False on a noatime mount
    unresettable: bool  # a file's atime could not be reset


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


def look(path: Path, *, now: float, reset: bool) -> Seen:
    """Gather evidence for the unit. With reset, lower the atime of each file that was read."""
    path = Path(path)
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return Seen(None, 0, True, False)
    is_link = stat.S_ISLNK(top.st_mode)
    # The evidence of a link lives in its parent directory, so that file system counts.
    tracked = _tracked(path.parent if is_link else path)
    walk = _Walk(now, reset and _resets_atime())
    if is_link:
        walk.note(top.st_mtime)
    elif stat.S_ISREG(top.st_mode):
        walk.file_or_vanished(top, os.fspath(path), None)
    elif stat.S_ISDIR(top.st_mode):
        walk.tree(os.fspath(path), top)
    return Seen(walk.newest, walk.size, tracked, walk.unresettable)


def last_used(looks: Iterable[Seen], *, now: float) -> tuple[float | None, bool]:
    """Return the newest use over the looks, and whether atime is tracked for all of them.

    A look with an unresettable file counts as a use now. Untracked gives (None, False).
    """
    looks = list(looks)
    if not all(seen.atime_tracked for seen in looks):
        return None, False
    if any(seen.unresettable for seen in looks):
        return now, True
    return max((seen.last_used for seen in looks if seen.last_used is not None), default=None), True


@dataclass
class _Frame:
    path: str
    fd: int
    pending: list[tuple[str, os.stat_result]] = field(default_factory=list)  # subdirs to enter


class _Walk:
    def __init__(self, now: float, resets: bool) -> None:
        self.now = now
        self.resets = resets
        self.newest: float | None = None
        self.size = 0
        self.unresettable = False
        self.hidden = False  # an entry of the current directory cannot be seen

    def note(self, *times: float) -> None:
        for value in times:
            if value <= self.now and (self.newest is None or value > self.newest):
                self.newest = value

    def tree(self, top: str, top_info: os.stat_result) -> None:
        """Walk relative to directory fds, without recursion. A swapped-in symlink is never entered.

        A directory that cannot be read or searched counts by its own times, noted from
        its parent (for the top, from `top_info`). The walk skips its contents.
        The walk closes the fd of a directory before it enters the directory's last
        subdirectory, so a deep chain holds one fd.
        """
        stack: list[_Frame] = []  # the directories that still have subdirectories to enter
        try:
            fd = self.open_dir(top, None, top_info)
            if fd is None:
                return
            self.enter(stack, top, fd)
            while stack:
                frame = stack[-1]
                if not frame.pending:
                    stack.pop()
                    os.close(frame.fd)
                    continue
                name, info = frame.pending.pop()
                child = self.open_dir(name, frame.fd, info, frame.path)
                if not frame.pending:
                    stack.pop()
                    os.close(frame.fd)
                if child is not None:
                    self.enter(stack, os.path.join(frame.path, name), child)
        finally:
            for frame in stack:
                os.close(frame.fd)

    def open_dir(
        self, name: str, dir_fd: int | None, info: os.stat_result, parent: str | None = None
    ) -> int | None:
        """Open a directory that lstat found. None if it vanished, was swapped or is unreadable."""
        try:
            fd = os.open(name, _OPEN_DIR, dir_fd=dir_fd)
        except PermissionError:
            self.note(info.st_mtime, info.st_ctime)  # the parent did this, but the top has none
            where = name if parent is None else os.path.join(parent, name)
            log.debug(f"{where} cannot be read, so its contents are skipped")
            return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:  # swapped for a symlink
                return None
            raise
        try:
            now = os.fstat(fd)
            if (now.st_dev, now.st_ino) != (info.st_dev, info.st_ino):
                os.close(fd)  # swapped for another directory
                return None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def enter(self, stack: list["_Frame"], path: str, fd: int) -> None:
        """Push the directory with its real subdirectories. Handle its files here."""
        frame = _Frame(path, fd)
        stack.append(frame)
        info = os.fstat(fd)
        self.note(info.st_mtime, info.st_ctime)
        self.hidden = not self.searchable(fd)
        if not self.hidden:
            try:
                with os.scandir(fd) as listing:
                    names = [entry.name for entry in listing]
            except (FileNotFoundError, PermissionError):
                names = []
                self.hidden = True
            for name in names:
                entry = self.entry(name, fd)
                if entry is None:
                    continue
                if stat.S_ISDIR(entry.st_mode):
                    self.note(entry.st_mtime, entry.st_ctime)
                    frame.pending.append((name, entry))
                elif stat.S_ISREG(entry.st_mode):
                    self.file_or_vanished(entry, name, fd)
        if self.hidden:
            frame.pending.clear()
            log.debug(f"{path} cannot be searched, so its contents are skipped")

    @staticmethod
    def searchable(fd: int) -> bool:
        """Probe search permission. Without it, lstat of an entry fails."""
        try:
            os.stat(".", dir_fd=fd, follow_symlinks=False)
        except PermissionError:
            return False
        return True

    def entry(self, name: str, dir_fd: int) -> os.stat_result | None:
        """None for an entry that vanished, or that a directory without search permission hides."""
        try:
            return os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except PermissionError:
            self.hidden = True
            return None

    def file_or_vanished(self, info: os.stat_result, name: str, dir_fd: int | None) -> None:
        try:
            self._file(info, name, dir_fd)
        except FileNotFoundError:
            pass

    def _file(self, info: os.stat_result, name: str, dir_fd: int | None) -> None:
        if self.resets and info.st_atime_ns >= info.st_mtime_ns:
            self._reset(info, name, dir_fd)
        self.size += info.st_size
        self.note(info.st_atime, info.st_mtime)

    def _reset(self, info: os.stat_result, name: str, dir_fd: int | None) -> None:
        if info.st_mtime_ns <= 0:
            self.unresettable = True  # APFS never updates a negative or zero atime on a read
            return
        try:
            set_atime(name, max(0, info.st_mtime_ns - _NS), dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno not in _UNRESETTABLE:
                raise
            self.unresettable = True


def _resets_atime() -> bool:
    return sys.platform == "darwin"


def _tracked(path: Path) -> bool:
    try:
        return not noatime(path)
    except FileNotFoundError:
        return True


def set_atime(path: Path | str, atime_ns: int, dir_fd: int | None = None) -> None:
    """Set the atime of a file. Leave its mtime and ctime. macOS only."""
    assert sys.platform == "darwin"
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    where = _AT_FDCWD if dir_fd is None else dir_fd
    if _utimensat(where, os.fsencode(path), times, _AT_SYMLINK_NOFOLLOW) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))


def set_atime_fd(fd: int, atime_ns: int) -> None:
    """Set the atime of an open file. Leave its mtime and ctime. macOS only."""
    assert sys.platform == "darwin"
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    if _futimens(fd, times) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def noatime(path: Path) -> bool:
    """Return True if the mount that holds the path does not update atime."""
    if sys.platform == "darwin":
        return _noatime_macos(path)
    return _noatime_linux(path)


def _noatime_macos(path: Path) -> bool:
    return bool(_statfs_flags(path) & MNT_NOATIME)


def _statfs_flags(path: Path) -> int:
    buffer = _Statfs()
    if _statfs(os.fsencode(path), ctypes.byref(buffer)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))
    return buffer.f_flags


def _noatime_linux(path: Path) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_NOATIME)
