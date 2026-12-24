"""What macOS and Linux share: directories by file descriptor, flock, sessions, the file limit."""

import errno
import fcntl
import os
import resource
import signal
import socket
import stat
import subprocess
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Self

import psutil

from housekeeping.platform._common import (
    DENIED_BY_PSUTIL,
    OWNER,
    SKIP,
    GrantFailed,
    SocketPair,
    ends_within,
)

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# The trash walk enters through the parent of its top, only a dir_fd. O_SEARCH and O_PATH
# need search permission only. The fallback O_RDONLY (macOS) also needs read permission.
_OPEN_ROOT = (
    (getattr(os, "O_SEARCH", None) or getattr(os, "O_PATH", None) or os.O_RDONLY)
    | os.O_DIRECTORY
    | _CLOEXEC
)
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

    Each platform's subclass adds rearm_atime, and its sync_file as _sync_file.
    """

    _sync_file: Callable[[int], None]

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
            return cls(os.open(path, _OPEN_ROOT), Path(path), grantable=grantable)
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
            _grant_by_name(self.fd, name)
        elif self.grantable:
            _fgrant(self.fd)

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
            _fgrant(self.fd)
        except OSError as error:  # the directory is open, so ENOENT is the fix failing
            raise GrantFailed(error.errno, error.strerror, error.filename) from error
        return op()


def _fgrant(fd: int) -> None:
    """Add S_IRWXU to an open directory."""
    mode = stat.S_IMODE(os.fstat(fd).st_mode) | stat.S_IRWXU
    try:
        os.fchmod(fd, mode)
    except OSError as error:
        if error.errno != errno.EBADF or not hasattr(os, "O_PATH"):
            raise
        os.chmod(f"/proc/self/fd/{fd}", mode)  # an O_PATH fd cannot take fchmod


def _grant_by_name(parent: int, name: str) -> None:
    """Add S_IRWXU to a directory that cannot be opened."""
    info = os.lstat(name, dir_fd=parent)
    if not stat.S_ISLNK(info.st_mode):
        _chmod_nofollow(name, stat.S_IMODE(info.st_mode) | stat.S_IRWXU, dir_fd=parent)


def _chmod_nofollow(path: str | Path, mode: int, *, dir_fd: int | None = None) -> None:
    """Chmod the path itself. Never touch a symlink, and fail closed if that is not possible."""
    if stat.S_ISLNK(os.lstat(path, dir_fd=dir_fd).st_mode):
        return
    if os.chmod in os.supports_follow_symlinks and (
        dir_fd is None or os.chmod in os.supports_dir_fd
    ):
        os.chmod(path, mode, dir_fd=dir_fd, follow_symlinks=False)
    elif hasattr(os, "O_PATH"):
        # Linux: chmod through the magic link of an O_PATH fd, which pins the inode.
        pinned = os.open(path, os.O_PATH | os.O_NOFOLLOW | _CLOEXEC, dir_fd=dir_fd)
        try:
            if not stat.S_ISLNK(os.fstat(pinned).st_mode):
                os.chmod(f"/proc/self/fd/{pinned}", mode)
        finally:
            os.close(pinned)
    else:
        raise PermissionError(errno.EPERM, "cannot change a mode without following a symlink")


# Moves -----


def move(src: Path, dst: Path) -> None:
    """Rename to a free path. A refused rename is tried once more with u+rwx on the source.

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
    _chmod_nofollow(src, mode | stat.S_IRWXU)
    try:
        os.rename(src, dst)
    except BaseException:
        with suppress(FileNotFoundError):
            _chmod_nofollow(src, mode)
        raise
    with suppress(OSError):  # it has moved, so a failure here must not read as a failed move
        _chmod_nofollow(dst, mode)


def move_back(src: Path, dst: Path) -> None:
    """Return to dst what `move` took from it. Only an empty directory at dst is replaced.

    A rename would replace a file or a link, so anything but a directory goes by a hard link.
    Where the link is refused, this raises and src stays: the member does not go back.
    """
    if stat.S_ISDIR(lstat(src).st_mode):
        return move(src, dst)
    os.link(src, dst, follow_symlinks=False)
    with suppress(OSError):  # it is back at dst; a purge deletes the spare name, or has claimed it
        os.unlink(src)


# The in-use snapshot -----


def _acts_as(proc: psutil.Process, uid: int, denied: list[str]) -> bool:
    """True when the real, effective or saved uid of the process is `uid`.

    A process with any of them can open this user's files. A denied read of the uids
    counts as yes and goes to `denied`. A gone process is not open, so it counts as no.
    """
    try:
        ids = proc.uids()
    except DENIED_BY_PSUTIL:
        denied.append(OWNER)
        return True
    except SKIP:
        return False
    return uid in (ids.real, ids.effective, ids.saved)


def processes_of_user() -> Iterator[tuple[psutil.Process, list[str]]]:
    """Each process that acts as this user, with a list that collects the sources it denies."""
    uid = os.getuid()
    for proc in psutil.process_iter():
        denied: list[str] = []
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


class ChoreSession:
    """A chore in a session of its own, so that one killpg reaches its whole tree.

    The group ID is safe to signal only until the chore is reaped: then a foreign group can get it.
    Each platform's subclass adds two methods. `_end_of(pid)` is a context manager that yields a
    descriptor that is ready once the process has ended, or None when it has ended already. It
    raises OSError. `_end_group` kills the group, and returns when no process of it is left that
    this user may signal.
    """

    _end_of: Callable[[int], AbstractContextManager[int | None]]
    _end_group: Callable[[Self], None]

    def __init__(self, process: subprocess.Popen, wakeup: SocketPair, resources: ExitStack) -> None:
        self._process = process
        self._end: int | None = None  # what `_end_of` yields for the chore
        self._wakeup = wakeup
        self._resources = resources
        self._reaping = False

    @classmethod
    def start(cls, argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int) -> Self:
        """Start the chore with no stdin, and stdout and stderr on `out`. Raises OSError."""
        if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:  # inherited
            # The system would reap the chore by itself, and its exit code would be lost.
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        with ExitStack() as stack:
            reader, writer = map(stack.enter_context, socket.socketpair())
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=cwd, env=env,
                start_new_session=True,
            )  # fmt: skip
            session = cls(process, (reader, writer), stack)
            try:
                session._end = stack.enter_context(cls._end_of(process.pid))
            except BaseException:
                session.kill_tree()
                raise
            session._resources = stack.pop_all()
            return session

    def wait(self, timeout: float) -> int:
        """The exit code. Raises subprocess.TimeoutExpired when the chore runs longer.

        A signal ends the wait when its handler raises. Not Popen.wait: a signal can interrupt it
        after the system has reaped the chore and before Popen knows.
        """
        if self._end is not None and not ends_within(timeout, self._end, self._wakeup):
            raise subprocess.TimeoutExpired(self._process.args, timeout)
        return self._reap()

    def kill_tree(self) -> None:
        """Kill the whole session. Returns when no process of it is left that this user may signal.

        When `wait` has begun to reap the chore, it ended by itself, and what it left goes on. A
        process that cannot end, for example one that a dead network drive holds, keeps this from
        returning, and a signal does not change that.
        """
        self._resources.close()  # first, so that `_end_group` has free descriptors
        if not self._reaping:
            try:
                self._end_group()
            except OSError:  # without a descriptor it cannot wait, but it can kill
                self._kill_group()
                self._reap()
                raise
        self._reap()

    def _kill_group(self) -> None:
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except PermissionError:
            # macOS says this also when all that is left of the group is the chore, and it has
            # ended or is about to. Signal 0 raises again when the chore is another user's.
            with suppress(ProcessLookupError):
                os.kill(self._process.pid, 0)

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

    def _reap(self) -> int:
        self._reaping = True  # first, because a signal can end this method at any point
        code = self._process.wait()
        self._resources.close()
        return code

    @property
    def notes(self) -> list[tuple[str, str]]:
        """Nothing to log."""
        return []


def raise_file_limit() -> list[tuple[str, str]]:
    """Deep trees in the chores need many open files. Children inherit the limit.

    Returns the notes to log, as (logger method, message).
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(hard, _FILE_LIMIT)
    if soft >= target:
        return []
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError) as error:
        return [("warning", f"cannot raise the file limit to {target}: {error}")]
    return []
