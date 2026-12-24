"""What macOS and Linux share: directories by file descriptor, flock, sessions, the file limit."""

import errno
import fcntl
import logging
import os
import resource
import signal
import socket
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Self

import psutil

from housekeeping import log
from housekeeping.platform._common import (
    DENIED_BY_PSUTIL,
    SKIP,
    Denials,
    GrantFailed,
    Note,
    ends_within,
    woken_through,
)

_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A FIFO or a device must not block the open or become the controlling terminal.
READ_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY
_BUSY = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)
_FILE_LIMIT = 10240
_DEFAULT_NAME_MAX = 255
TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


# Links -----


def lstat(path: str | os.PathLike, *, dir_fd: int | None = None) -> os.stat_result:
    return os.lstat(path, dir_fd=dir_fd)


def scandir(path: str | os.PathLike) -> AbstractContextManager[Iterator[os.DirEntry]]:
    return os.scandir(path)


def is_link(path: str | os.PathLike) -> bool:
    return os.path.islink(path)


def readlink(path: str | os.PathLike) -> str:
    return os.readlink(path)


def leads_away(link: Path, root: Path) -> bool:
    """Never: each path has one real path here."""
    return False


def holds_loaded_file(path: Path) -> bool:
    """Never: `used_paths` has every file that a process runs or maps."""
    return False


def realpath(path: str | os.PathLike, *, strict: bool = False) -> str:
    return os.path.realpath(path, strict=strict)


def command_line(program: Path, args: Iterable[str]) -> list[str]:
    return [str(program), *args]


def escape_literals(value: str) -> str:
    """As it is: a backslash escapes, as in a shell."""
    return value


def has_long_component(path: str) -> bool:
    """True when a component is longer in bytes than the NAME_MAX of the nearest existing ancestor.

    The caller has lstat's ENAMETOOLONG for the path. File systems that count characters, not
    bytes, accept a long multibyte name, and lstat reports nothing for it.
    """
    limit = _name_max(os.path.dirname(path))
    return any(len(os.fsencode(part)) > limit for part in path.split("/"))


def _name_max(directory: str) -> int:
    """NAME_MAX of the nearest existing ancestor of `directory`, or 255 when it cannot be read."""
    while True:
        try:
            limit = os.pathconf(directory, "PC_NAME_MAX")
        except OSError:
            parent = os.path.dirname(directory)
            if parent == directory:
                return _DEFAULT_NAME_MAX
            directory = parent
        else:
            return limit if limit > 0 else _DEFAULT_NAME_MAX


# Directories -----


def mount_points() -> list[Path]:
    return [Path(partition.mountpoint) for partition in psutil.disk_partitions(all=True)]


def writable(directory: Path) -> bool:
    return os.access(directory, os.W_OK | os.X_OK)


class FdDir:
    """A directory held by an fd. Entries are addressed relative to it and never followed.

    Each platform's subclass adds rearm_atime, its sync_file as _sync_file, and:
    _open_top(path): open a directory with search permission only. Links are followed.
    _chmod_fd(fd, mode): chmod an open directory, also one from _open_top.
    _chmod_nofollow(path, mode, *, dir_fd=None): chmod the path itself. Never touches a symlink.
    """

    _sync_file: Callable[[int], None]
    _open_top: Callable[[Path], int]
    _chmod_fd: Callable[[int, int], None]
    _chmod_nofollow: Callable[..., None]

    def __init__(self, fd: int, path: Path, *, grantable: bool) -> None:
        self.fd = fd
        self.path = path
        self.grantable = grantable

    @classmethod
    def at(cls, path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> Self | None:
        """Open the path. Without `seen`, follow links in it; on Linux the fd cannot list.

        With `seen`, as Dir.open: the path itself, never followed, and None unless it is
        the directory that `seen` describes.
        """
        if seen is None:
            return cls(cls._open_top(path), Path(path), grantable=grantable)
        return cls._verified(path, seen, Path(path), dir_fd=None, grantable=grantable)

    def stat(self) -> os.stat_result:
        return os.fstat(self.fd)

    def names(self) -> list[str]:
        with os.scandir(self.fd) as entries:
            return [entry.name for entry in entries]

    def lstat(self, name: str) -> os.stat_result:
        return lstat(name, dir_fd=self.fd)

    def open(self, name: str, seen: os.stat_result) -> Self | None:
        return self._verified(name, seen, self.path / name, dir_fd=self.fd, grantable=True)

    @classmethod
    def _verified(
        cls,
        name: str | Path,
        seen: os.stat_result,
        path: Path,
        *,
        dir_fd: int | None,
        grantable: bool,
    ) -> Self | None:
        """Open a directory without following it. None unless it is the one `seen` describes."""
        try:
            fd = os.open(name, _OPEN_DIR, dir_fd=dir_fd)
        except NotADirectoryError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:  # swapped for a symlink
                return None
            raise
        try:
            now = os.fstat(fd)
        except BaseException:
            os.close(fd)
            raise
        if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino):
            os.close(fd)  # swapped for another directory
            return None
        return cls(fd, path, grantable=grantable)

    def unlink(self, name: str) -> None:
        self._granting(lambda: os.unlink(name, dir_fd=self.fd))

    def rmdir(self, name: str) -> None:
        self._granting(lambda: os.rmdir(name, dir_fd=self.fd))

    def grant(self, name: str | None = None) -> None:
        if name is not None:
            self._grant_by_name(name)
        elif self.grantable:
            self._grant_self()

    def sync(self) -> None:
        fd = os.open(".", _OPEN_DIR, dir_fd=self.fd)  # fsync refuses the O_PATH fd of `at`
        try:
            self._sync_file(fd)
        finally:
            os.close(fd)

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _granting(self, op: Callable[[], None]) -> None:
        """Run op. On PermissionError in a grantable directory, grant it and run op once more."""
        try:
            return op()
        except PermissionError:
            if not self.grantable:
                raise
        try:
            self._grant_self()
        except OSError as error:  # the directory is open, so ENOENT is the fix failing
            raise GrantFailed(error.errno, error.strerror, error.filename) from error
        return op()

    def _grant_self(self) -> None:
        self._chmod_fd(self.fd, stat.S_IMODE(self.stat().st_mode) | stat.S_IRWXU)

    def _grant_by_name(self, name: str) -> None:
        """Add S_IRWXU to a directory that cannot be opened."""
        info = self.lstat(name)
        if not stat.S_ISLNK(info.st_mode):
            self._chmod_nofollow(name, stat.S_IMODE(info.st_mode) | stat.S_IRWXU, dir_fd=self.fd)


# Moves -----


def move_with(src: Path, dst: Path, chmod: Callable[[Path, int], None]) -> None:
    """Rename to a free path. A refused rename is tried once more with u+rwx on the source, which
    `chmod`, the `_chmod_nofollow` of the platform, sets.

    The source has its own mode again afterwards, wherever it then is. Within one directory a
    rename needs no permission on the source, so its mode never changes.
    """
    before = lstat(src)
    try:
        return os.rename(src, dst)
    except PermissionError:
        if stat.S_ISLNK(before.st_mode) or src.parent == dst.parent:
            raise
    mode = stat.S_IMODE(before.st_mode)
    chmod(src, mode | stat.S_IRWXU)
    try:
        os.rename(src, dst)
    except BaseException:
        _restore_mode(src, mode, chmod)
        raise
    _restore_mode(dst, mode, chmod)


def _restore_mode(path: Path, mode: int, chmod: Callable[[Path, int], None]) -> None:
    """A failure is only logged, because it says nothing about the move."""
    try:
        chmod(path, mode)
    except FileNotFoundError:  # another process moved or deleted it
        pass
    except OSError as error:
        log.warning(f"the mode of {path} cannot be set back to {mode:#o}: {error}")


def move_back_with(src: Path, dst: Path, chmod: Callable[[Path, int], None]) -> None:
    """Return to dst what `move_with` took from it. Only an empty directory at dst is replaced.

    A rename would replace a file or a link, so anything but a directory goes by a hard link.
    Where the link is refused, this raises and src stays: the member does not go back.
    """
    if stat.S_ISDIR(lstat(src).st_mode):
        return move_with(src, dst, chmod)
    os.link(src, dst, follow_symlinks=False)
    with suppress(OSError):  # it is back at dst; a purge deletes the spare name, or has claimed it
        os.unlink(src)


# The in-use snapshot -----


def _acts_as(proc: psutil.Process, uid: int, denied: Denials) -> bool:
    """True when the real, effective or saved uid of the process is `uid`.

    A process with any of them can open this user's files. A denied read of the uids
    counts as yes and goes to `denied`. A gone process is not open, so it counts as no.
    """
    try:
        ids = proc.uids()
    except DENIED_BY_PSUTIL:
        denied.owner = True
        return True
    except SKIP:
        return False
    return uid in (ids.real, ids.effective, ids.saved)


def processes_of_user() -> Iterator[tuple[psutil.Process, Denials]]:
    """Each process that acts as this user, with the record of what it denies."""
    uid = os.getuid()
    for proc in psutil.process_iter():
        denied = Denials()
        if _acts_as(proc, uid, denied):
            yield proc, denied


def canonical_with(
    path: str, realpath: Callable[[str], str], own_name: Callable[[str], str]
) -> str:
    """The real path. A symlink keeps its own name, in the form `own_name` gives for its path."""
    if is_link(path):
        return os.path.join(realpath(os.path.dirname(path) or "."), own_name(path))
    return realpath(path)


# Locks and chore processes -----


@contextmanager
def try_lock(path: Path, *, create: bool = True) -> Iterator[bool]:
    """Yield False if another process holds the flock on the file, else True. Never waits.

    A missing file yields True with `create=False`. With `create=True` the file is created
    and locked. A parent that is missing or is not a directory yields True: no tool uses
    that cache.
    """
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    try:
        fd = os.open(path, flags, 0o644)
    except (FileNotFoundError, NotADirectoryError):
        fd = None
    if fd is None:
        yield True
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
            held = False
        else:
            held = True
        yield held
    finally:
        os.close(fd)


def woken_by_signals() -> AbstractContextManager[socket.socket]:
    return woken_through(socket.socketpair)


class ChoreSession:
    """A chore in a session of its own, so that killpg reaches its tree.

    The group ID is safe to signal only until the chore is reaped: then a foreign group can get it.
    Each platform's subclass adds `_end_of(pid)`, a context manager that yields a descriptor that is
    ready once the process has ended, or None when it has ended already. It raises OSError.
    """

    _end_of: Callable[[int], AbstractContextManager[int | None]]

    def __init__(
        self, process: subprocess.Popen, signals: socket.socket, note: Callable[[Note], None]
    ) -> None:
        self._note = note
        self._process = process
        self._end: int | None = None  # what `_end_of` yields for the chore
        self._signals = signals
        self._resources = ExitStack()

    @classmethod
    def start(
        cls, argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int,
        signals: socket.socket, note: Callable[[Note], None],
    ) -> Self:  # fmt: skip
        """Start the chore with no stdin, and stdout and stderr on `out`. Raises OSError."""
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:  # inherited
            # The system would reap the chore by itself, and its exit code would be lost.
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        process = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=cwd, env=env,
            start_new_session=True,
        )  # fmt: skip
        session = cls(process, signals, note)
        try:
            session._end = session._resources.enter_context(cls._end_of(process.pid))
        except BaseException:
            session.kill_tree()
            raise
        return session

    def wait(self, timeout: float) -> None:
        """Return once the chore has ended. Raises subprocess.TimeoutExpired when it runs longer.

        A signal ends the wait when its handler raises.
        """
        if self._end is not None and not ends_within(timeout, self._end, self._signals):
            raise subprocess.TimeoutExpired(self._process.args, timeout)

    def finish(self) -> int:
        """The exit code of the chore, which has ended. What it left running goes on."""
        self._resources.close()  # before the reap, because `_end_of` can still use the ID
        return self._process.wait()

    def kill_tree(self) -> None:
        """Kill every process of the group and reap the chore. The others may still be ending.

        An error of the system goes to `note`. The chore may then still run, and is not reaped.
        Not killed: a process that this user may not signal, and what it starts. A process that
        changes its group during the kill may be missed. A chore whose first process cannot end, for
        example because a dead network drive holds it, or is another user's while a child is not,
        keeps this from returning, and a signal does not change that.
        """
        try:
            self._kill()
            self.finish()
        except OSError as error:
            problem = "The runner cannot kill the chore, which may still run"
            self._note(Note(logging.ERROR, f"{problem}: {error}"))

    def _kill(self) -> None:
        self._kill_group()  # one is enough on Linux, where a fork fails that a signal interrupts

    def _kill_group(self) -> None:
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except PermissionError:
            # macOS says this also when all that is left of the group is the chore, and it has
            # ended or is about to. Signal 0 raises again when the chore is another user's.
            with suppress(ProcessLookupError):
                os.kill(self._process.pid, 0)


def raise_file_limit() -> list[Note]:
    """Deep trees in the chores need many open files. Children inherit the limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(hard, _FILE_LIMIT)
    if soft >= target:
        return []
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError) as error:
        return [Note(logging.WARNING, f"cannot raise the file limit to {target}: {error}")]
    return []
