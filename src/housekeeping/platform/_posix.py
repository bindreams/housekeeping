"""What macOS and Linux share: directories by file descriptor."""

import errno
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Self

from housekeeping.platform._common import GrantFailed

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# The trash walk enters through the parent of its top, only a dir_fd. O_SEARCH and O_PATH
# need search permission only. The fallback O_RDONLY (macOS) also needs read permission.
_OPEN_ROOT = (
    (getattr(os, "O_SEARCH", None) or getattr(os, "O_PATH", None) or os.O_RDONLY)
    | os.O_DIRECTORY
    | _CLOEXEC
)


class FdDir:
    """A directory held by an fd. Entries are addressed relative to it and never followed.

    Each platform's subclass adds rearm_atime.
    """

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
        return os.lstat(name, dir_fd=self.fd)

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
