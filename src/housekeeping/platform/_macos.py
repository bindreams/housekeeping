"""macOS."""

import ctypes
import errno
import fcntl
import functools
import logging
import os
import select
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import psutil

from housekeeping import log
from housekeeping.platform import _lsof
from housekeeping.platform._common import (
    DENIED_BY_PSUTIL,
    DENIES_ACCESS,
    BlindSpots,
    Note,
    argument_paths,
)
from housekeeping.platform._posix import (
    READ_FLAGS,
    TERMINATION_SIGNALS,
    ChoreSession,
    FdDir,
    canonical_with,
    command_line,
    escape_literals,
    has_long_component,
    holds_loaded_file,
    is_link,
    leads_away,
    lstat,
    mount_points,
    move_back_with,
    move_with,
    processes_of_user,
    raise_file_limit,
    readlink,
    realpath,
    scandir,
    try_lock,
    woken_by_signals,
    writable,
)

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "atime_tracked",
    "canonical",
    "command_line",
    "escape_literals",
    "has_long_component",
    "holds_loaded_file",
    "is_link",
    "leads_away",
    "lstat",
    "mount_points",
    "move",
    "move_back",
    "open_dir",
    "raise_file_limit",
    "read_quietly",
    "readlink",
    "realpath",
    "rearm_atime",
    "scandir",
    "sync_file",
    "try_lock",
    "used_paths",
    "woken_by_signals",
    "writable",
]

_AT_FDCWD = -2
_UTIME_OMIT = -2
_AT_SYMLINK_NOFOLLOW = 0x20
MNT_NOATIME = 0x10000000
_NS = 1_000_000_000
_UNRESETTABLE = (errno.EPERM, errno.EACCES, errno.EROFS)
_PATH_BUFFER = 4096
_END_LIMIT = 60.0  # seconds: the failure bound on killed processes that may never end
_NO_FULL_SYNC = (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL)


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


def sync_file(fd: int) -> None:
    """Flush the drive's cache too, which fsync(2) does not do on macOS.

    A file system without that request, such as a network mount, gets the fsync.
    """
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    except OSError as error:
        if error.errno not in _NO_FULL_SYNC:
            raise
        os.fsync(fd)


# An SDK without O_SEARCH leaves O_RDONLY, which also needs read permission.
_OPEN_TOP = getattr(os, "O_SEARCH", os.O_RDONLY) | os.O_DIRECTORY | os.O_CLOEXEC


def _open_top(path: Path) -> int:
    return os.open(path, _OPEN_TOP)


def _chmod_fd(fd: int, mode: int) -> None:
    os.fchmod(fd, mode)


def _chmod_nofollow(path: str | Path, mode: int, *, dir_fd: int | None = None) -> None:
    if not stat.S_ISLNK(os.lstat(path, dir_fd=dir_fd).st_mode):
        os.chmod(path, mode, dir_fd=dir_fd, follow_symlinks=False)


class MacDir(FdDir):
    _sync_file = staticmethod(sync_file)
    _open_top = staticmethod(_open_top)
    _chmod_fd = staticmethod(_chmod_fd)
    _chmod_nofollow = staticmethod(_chmod_nofollow)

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


def move(src: Path, dst: Path) -> None:
    move_with(src, dst, _chmod_nofollow)


def move_back(src: Path, dst: Path) -> None:
    move_back_with(src, dst, _chmod_nofollow)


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


@contextmanager
def read_quietly(path: Path) -> Iterator[int]:
    """An fd for reading. On exit, the atime that reads moved is set back through the fd.

    Only a regular file's atime is set back; other kinds are not read.
    A failure to set it back is logged as a warning.
    """
    fd = os.open(path, READ_FLAGS)
    try:
        before = os.fstat(fd)
        restore = stat.S_ISREG(before.st_mode)
        try:
            yield fd
        finally:
            if restore:
                _restore_atime(path, fd, before)
    finally:
        os.close(fd)


def _restore_atime(path: Path, fd: int, before: os.stat_result) -> None:
    """Set the atime back through the open fd, so a swapped path cannot redirect it."""
    try:
        if os.fstat(fd).st_atime_ns != before.st_atime_ns:
            set_atime_fd(fd, before.st_atime_ns)
    except OSError as error:
        log.warning(f"the atime of {path} cannot be restored: {error}")


def used_paths() -> frozenset[str]:
    """Paths that lsof lists for this user, and the paths that processes name as arguments.

    A process that hides its open files is skipped, and the check logs one line for it: lsof
    does not list it, as it does for a process that runs setuid root. lsof lists a process by
    its effective uid, so a process with another effective uid is a candidate for that line.
    All processes whose uids are denied share one line.
    """
    started = time.time()
    found, listed = _lsof.paths()
    blind = BlindSpots()
    for proc, denied in processes_of_user():
        found |= argument_paths(proc, denied, canonical)
        if proc.pid in listed:
            continue
        cause = None
        if denied.sources:
            cause = DENIES_ACCESS
        elif not denied.owner and _lsof_omitted(proc, started):
            cause = "lsof does not list the process."
        blind.record(proc, denied, unseen="open files", cause=cause)
    blind.log_unknown()
    return frozenset(found)


def canonical(path: str) -> str:
    """The real path in the form that lsof prints. A symlink keeps its own name.

    lsof prints the on-disk case and Unicode normalization, and `/Users` for
    `/System/Volumes/Data/Users`. A path that is spelled in another way must get the same form,
    or a used unit looks unused. A symlink's own name gets that form from getattrlist, because
    realpath resolves it.
    """
    return canonical_with(
        path, _realpath, lambda link: _attribute(link, _ATTR_CMN_NAME) or os.path.basename(link)
    )


def _realpath(path: str) -> str:
    real = _libc_realpath(path)
    if real is None:
        return os.path.realpath(path)
    # Not asked for a file: the kernel can answer with another of its hard links.
    directory, name = (real, "") if os.path.isdir(real) else os.path.split(real)
    plain = _attribute(directory, _ATTR_CMN_FULLPATH)
    return os.path.join(plain, name) if plain and name else plain or real


def _lsof_omitted(proc: psutil.Process, since: float) -> bool:
    """True for a live process that lsof did not list, though it existed when lsof started.

    A zombie holds no files. A process that started after `since` can be missing from the list.
    """
    try:
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return proc.create_time() < since
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except DENIED_BY_PSUTIL:
        return True


def _libc_realpath(path: str) -> str | None:
    """macOS realpath(3). It returns the on-disk case and normalization and opens nothing."""
    buffer = ctypes.create_string_buffer(_PATH_BUFFER)
    if _path_libc().realpath(os.fsencode(path), buffer) is None:
        return None
    return os.fsdecode(buffer.value)


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_ushort),
        ("reserved", ctypes.c_ushort),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMN_NAME = 0x1
_ATTR_CMN_FULLPATH = 0x08000000
_FSOPT_NOFOLLOW = 0x1


@functools.cache
def _path_libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.realpath.restype = ctypes.c_void_p
    libc.realpath.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    libc.getattrlist.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(_AttrList),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    ]
    return libc


def _attribute(path: str, attribute: int) -> str | None:
    """The on-disk name or full path of the entry from getattrlist. A symlink is not followed.

    It needs search permission on the parents and opens nothing.
    """
    wanted = _AttrList(_ATTR_BIT_MAP_COUNT, 0, attribute, 0, 0, 0, 0)
    buffer = ctypes.create_string_buffer(_PATH_BUFFER)
    args = (os.fsencode(path), ctypes.byref(wanted), buffer, len(buffer), _FSOPT_NOFOLLOW)
    if _path_libc().getattrlist(*args):
        return None
    # The buffer holds a length, then an attrreference whose offset counts from itself.
    offset = ctypes.c_int32.from_buffer(buffer, 4).value
    length = ctypes.c_uint32.from_buffer(buffer, 8).value
    return os.fsdecode(ctypes.string_at(ctypes.addressof(buffer) + 4 + offset, length - 1))


class ChoreProcess(ChoreSession):
    @staticmethod
    @contextmanager
    def _end_of(pid: int) -> Iterator[int | None]:
        with closing(select.kqueue()) as queue:
            yield queue.fileno() if _watch(queue, pid) else None

    def _kill(self) -> None:
        """`note` gets the names of the processes that did not end within the limit."""
        self._resources.close()  # first, so that the kill has free descriptors
        try:
            self._kill_until_ended()
        except OSError as error:
            self._kill_group()
            problem = "The runner killed the chore, but cannot see whether a child process is left"
            self._note(Note(logging.ERROR, f"{problem}: {error}"))

    def _kill_until_ended(self) -> None:
        """Kill until a list of the group has only processes that had ended before it was made, as
        `_watch` sees it: one of them may still be exiting and hold its files for a moment.

        One killpg can miss a child that is forked meanwhile. And one that finds nobody proves
        nothing: a process of its list can fork and end before its turn.

        After the limit, no round waits. One that has not ended by then is named to `note` and
        no longer looked at, so the rounds end once a list has nobody new.
        """
        deadline = time.monotonic() + _END_LIMIT
        ended: set[int] = set()  # those whose end was seen in the last round
        stuck: set[int] = set()  # those that had not ended at the limit
        with closing(select.kqueue()) as queue:
            while True:
                listed = _pids_in_group(self._process.pid)
                watched = {pid for pid in listed if _watch(queue, pid)}
                reached = {pid for pid in watched - stuck if not self._spared(pid)}
                self._kill_group()
                if not reached and listed - watched <= ended:
                    break
                left = {pid for pid in reached if not self._spared(pid)}
                ended = listed - watched
                while left:
                    seconds = max(deadline - time.monotonic(), 0)
                    seen = {event.ident for event in queue.control(None, len(left), seconds)}
                    if not seen:
                        stuck |= left
                        break
                    ended |= seen
                    left -= seen
        if stuck:
            pids = ", ".join(map(str, sorted(stuck)))
            problem = "These processes of the chore did not end after the kill"
            self._note(Note(logging.ERROR, f"{problem}: {pids}"))

    def _spared(self, pid: int) -> bool:
        """Whether _kill_group does not reach this process: it lives, and has left the group or is
        another user's. False when it has ended.
        """
        try:
            if os.getpgid(pid) != self._process.pid:
                return True
            os.kill(pid, 0)
        except PermissionError:
            return True
        except ProcessLookupError:
            pass
        return False


def _watch(queue: "select.kqueue", pid: int) -> bool:
    """Let the queue report the end of the process. False when it has ended already, or is still
    exiting: such a process can hold its files for a moment.
    """
    end = select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)
    try:
        queue.control([end], 0)
    except ProcessLookupError:
        return False
    return True


def _pids_in_group(group: int) -> set[int]:
    """All at one moment, also those that have ended and are not reaped. The group is not empty."""
    size = 64
    while True:
        pids = (ctypes.c_int * size)()
        count = _libc.proc_listpgrppids(group, pids, ctypes.sizeof(pids))
        if count <= 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        if count < size:
            return set(pids[:count])
        size *= 2
