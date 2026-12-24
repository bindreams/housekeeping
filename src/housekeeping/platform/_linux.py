"""Linux."""

import errno
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import psutil

from housekeeping.platform._common import (
    DENIES_ACCESS,
    BlindSpots,
    Denials,
    InUseUnknown,
    argument_paths,
    call,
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

_NOT_OPEN = (errno.ENOENT, errno.ESRCH)  # the fd or the process is gone
_DENIED = (errno.EACCES, errno.EPERM)  # skipped like psutil.AccessDenied


def sync_file(fd: int) -> None:
    os.fsync(fd)


def _open_top(path: Path) -> int:
    return os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)  # it cannot list


def _chmod_fd(fd: int, mode: int) -> None:
    try:
        os.fchmod(fd, mode)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
        os.chmod(f"/proc/self/fd/{fd}", mode)  # an O_PATH fd cannot take fchmod


def _chmod_nofollow(path: str | Path, mode: int, *, dir_fd: int | None = None) -> None:
    """Through the magic link of an O_PATH fd, which pins the inode."""
    pinned = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if not stat.S_ISLNK(os.fstat(pinned).st_mode):
            os.chmod(f"/proc/self/fd/{pinned}", mode)
    finally:
        os.close(pinned)


class LinuxDir(FdDir):
    _sync_file = staticmethod(sync_file)
    _open_top = staticmethod(_open_top)
    _chmod_fd = staticmethod(_chmod_fd)
    _chmod_nofollow = staticmethod(_chmod_nofollow)

    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        """Nothing to do: the kernel's relatime records the next read."""
        return True


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    """Nothing to do, as in LinuxDir.rearm_atime."""
    return True


def open_dir(path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> LinuxDir | None:
    return LinuxDir.at(path, grantable=grantable, seen=seen)


def move(src: Path, dst: Path) -> None:
    move_with(src, dst, _chmod_nofollow)


def move_back(src: Path, dst: Path) -> None:
    move_back_with(src, dst, _chmod_nofollow)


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
    blind = BlindSpots()
    for proc, denied in processes_of_user():
        found |= _process_paths(proc, denied)
        cause = DENIES_ACCESS if denied.sources else None
        blind.record(proc, denied, unseen="open files", cause=cause)
    blind.log_unknown()
    return frozenset(found)


def _process_paths(proc: psutil.Process, denied: Denials) -> set[str]:
    """Paths of one process. `denied` records what the process denies."""
    found: set[str] = set()
    found.update(f.path for f in call(proc, "open_files", denied) or ())
    found.update(m.path for m in call(proc, "memory_maps", denied) or ())
    found.add(call(proc, "cwd", denied) or "")
    found.add(call(proc, "exe", denied) or "")
    found |= _proc_fd_paths(proc.pid, denied=denied)
    found = {p for p in found if os.path.isabs(p)}
    return found | argument_paths(proc, denied, canonical)


def _raise_if_doubt(error: OSError, path: str, denied: Denials) -> None:
    """Return when `error` means the fd or process is gone or denied; else the check is unknown.

    A denial goes to `denied`. A gone fd or process is not open, so it is not noted.
    """
    if error.errno in _DENIED:
        denied.sources = True
    elif error.errno not in _NOT_OPEN:
        raise InUseUnknown(f"Cannot read {path}: {error}") from error


def _proc_fd_paths(pid: int, proc_root: str = "/proc", denied: Denials | None = None) -> set[str]:
    """Targets of the fd links, for every fd.

    psutil `open_files` leaves out directories and, without a message, an fd whose path
    is longer than PATH_MAX (readlink gives ENAMETOOLONG). Such an fd makes the check unknown.
    A link or directory that the kernel denies is skipped and recorded in `denied`.
    """
    denied = Denials() if denied is None else denied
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
    def _end_of(pid: int) -> Iterator[int]:
        """A thread waits, because `pidfd_open` needs Linux 5.3. The exit joins it, so it needs the
        process to have ended or to be killed. Without the exit, both the thread and the descriptor
        that it writes to stay.
        """
        end = os.eventfd(0)

        def wait() -> None:
            # Another wait can reap a chore that the runner could not kill. It has ended then too.
            with suppress(ChildProcessError):
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
            os.eventfd_write(end, 1)

        # A daemon, and no `finally` around the yield: the exit of the runner frees this generator, and
        # a join would then wait forever for the thread of a chore that the runner may not kill.
        thread = threading.Thread(target=wait, daemon=True)
        try:
            thread.start()
        except RuntimeError as error:
            os.close(end)
            raise OSError(str(error)) from error
        yield end
        thread.join()
        os.close(end)
