"""Linux."""

import errno
import os
from collections.abc import Iterator
from contextlib import contextmanager
from multiprocessing import connection
from pathlib import Path

import psutil

from housekeeping.platform._common import (
    OWNER,
    InUseUnknown,
    argument_paths,
    call,
    command,
    log_blind,
    log_unknown_owners,
)
from housekeeping.platform._posix import (
    READ_FLAGS,
    TERMINATION_SIGNALS,
    ChoreSession,
    FdDir,
    canonical_with,
    escape_literals,
    has_long_component,
    holds_loaded_file,
    is_link,
    leads_away,
    lstat,
    mount_points,
    move,
    move_back,
    processes_of_user,
    raise_file_limit,
    readlink,
    realpath,
    scandir,
    try_lock,
    writable,
)

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "atime_tracked",
    "canonical",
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
    "writable",
]

_NOT_OPEN = (errno.ENOENT, errno.ESRCH)  # the fd or the process is gone
_DENIED = (errno.EACCES, errno.EPERM)  # skipped like psutil.AccessDenied


def sync_file(fd: int) -> None:
    os.fsync(fd)


class LinuxDir(FdDir):
    _sync_file = staticmethod(sync_file)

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


@contextmanager
def read_quietly(path: Path) -> Iterator[int]:
    """An fd for reading, opened with O_NOATIME.

    O_NOATIME needs file ownership, so a refusal opens without it, and a read moves the atime.
    """
    try:
        fd = os.open(path, READ_FLAGS | os.O_NOATIME)
    except PermissionError:
        fd = os.open(path, READ_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def canonical(path: str) -> str:
    """The real path. A symlink keeps its own name."""
    return canonical_with(path, os.path.realpath, os.path.basename)


def used_paths() -> frozenset[str]:
    """Paths that processes of this user have open, map, run, work in or name as arguments.

    What a process denies is left out. One line is logged for each process of this user that
    denies something, and one for all whose uids are denied.
    """
    found: set[str] = set()
    unknown: list[str] = []
    for proc, denied in processes_of_user():
        found |= _process_paths(proc, denied)
        if OWNER in denied:
            unknown.append(command(proc))
        elif denied:
            log_blind(proc, "open files", "The process denies access.")
    log_unknown_owners(unknown)
    return frozenset(found)


def _process_paths(proc: psutil.Process, denied: list[str]) -> set[str]:
    """Paths of one process. `denied` collects each source that the process denies."""
    found: set[str] = set()
    found.update(f.path for f in call(proc, "open_files", denied) or ())
    found.update(m.path for m in call(proc, "memory_maps", denied) or ())
    found.add(call(proc, "cwd", denied) or "")
    found.add(call(proc, "exe", denied) or "")
    found |= _proc_fd_paths(proc.pid, denied=denied)
    found = {p for p in found if os.path.isabs(p)}
    return found | argument_paths(proc, denied, canonical)


def _raise_if_doubt(error: OSError, path: str, denied: list[str]) -> None:
    """Return when `error` means the fd or process is gone or denied; else the check is unknown.

    A denial goes to `denied`. A gone fd or process is not open, so it is not noted.
    """
    if error.errno in _DENIED:
        denied.append(path)
    elif error.errno not in _NOT_OPEN:
        raise InUseUnknown(f"Cannot read {path}: {error}") from error


def _proc_fd_paths(pid: int, proc_root: str = "/proc", denied: list[str] | None = None) -> set[str]:
    """Targets of the fd links, for every fd.

    psutil `open_files` leaves out directories and, without a message, an fd whose path
    is longer than PATH_MAX (readlink gives ENAMETOOLONG). Such an fd makes the check unknown.
    A link or directory that the kernel denies is skipped and appended to `denied`.
    """
    denied = [] if denied is None else denied
    fd_dir = os.path.join(proc_root, str(pid), "fd")
    found: set[str] = set()
    try:
        names = os.listdir(fd_dir)
    except OSError as error:
        _raise_if_doubt(error, fd_dir, denied)
        return found
    for name in names:
        link = os.path.join(fd_dir, name)
        try:
            target = os.readlink(link)
        except OSError as error:
            _raise_if_doubt(error, link, denied)
            continue
        if os.path.isabs(target):
            found.add(target)
            found.add(target.removesuffix(" (deleted)"))
    return found


class ChoreProcess(ChoreSession):
    @staticmethod
    @contextmanager
    def _end_of(pid: int) -> Iterator[int | None]:
        try:
            end = os.pidfd_open(pid)
        except ProcessLookupError:
            end = None
        try:
            yield end
        finally:
            if end is not None:
                os.close(end)

    def _end_group(self) -> None:
        """One killpg reaches every process: the kernel refuses a fork to one that has a signal.

        So none is missing on the list after it.
        """
        self._kill_group()
        for pid in psutil.pids():
            if self._spared(pid):
                continue
            with self._end_of(pid) as end:
                # Again, because a process can come within reach late, when root gives up its rights.
                self._kill_group()
                if end is not None and not self._spared(pid):
                    connection.wait([end])
