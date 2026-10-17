"""Remove a unit: rename it into a trash dir, then delete it there.

The rename is atomic, so a tool never sees half a unit.
"""

import errno
import os
import re
import secrets
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import psutil

from housekeeping import inuse, log
from housekeeping.config import Config

TRASH_NAME = ".housekeeping-trash"
_ENTRY_NAME = re.compile(r"[0-9a-f]{16}")


class MountInUnit(OSError):
    """The unit holds a mount point.

    The check before the delete changes nothing. The in-place walk stops at the mount,
    and the files that it passed can be gone.
    """


class Leftover(OSError):
    """The unit moved away, but its trash entry is not fully deleted."""


class _InPlaceFailure(OSError):
    """A failed in-place delete. OSError(ENOENT, ...) would turn into FileNotFoundError."""


class MountInTrash(Leftover):
    """The delete walk found a mount point inside a trash entry. The entry stays."""


def remove(unit: Path, config: Config, *, in_place: bool = True) -> bool:
    """Remove the unit. Return False, with no change, if no trash dir fits and in_place is off."""
    unit = Path(unit)
    check_mounts(unit)
    try:
        before = os.lstat(unit)
    except FileNotFoundError:
        return True
    for base in config.trash_dirs:
        trash = _prepare(base, unit, before.st_dev)
        if trash is None:
            continue
        try:
            entry = _rename(unit, before, trash)
        except FileNotFoundError:
            if os.path.lexists(unit):
                raise
            return True
        if entry is not None:
            _delete(entry, in_trash=True)
            return True
    if not in_place:
        return False
    mount = _mount_of(unit)
    _delete(unit, in_trash=False)
    log.info(f"deleted in place: no trash dir on {mount}")
    return True


def purge(config: Config) -> list[str]:
    """Empty the own entries of every trash dir. Return one message per failure; do not log."""
    errors: list[str] = []
    for base in config.trash_dirs:
        trash = base / TRASH_NAME
        try:
            names = sorted(name for name in os.listdir(trash) if _ENTRY_NAME.fullmatch(name))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            errors.append(str(error))
            continue
        for name in names:
            try:
                check_mounts(trash / name)
                _delete(trash / name, in_trash=True)
            except OSError as error:
                errors.append(str(error))
    return errors


# Mounts =====


def check_mounts(unit: Path) -> None:
    """Refuse a unit that is, or holds, a mount point. A symlink unit counts as the link."""
    own_path = Path(inuse.canonical(str(unit)))
    for partition in psutil.disk_partitions(all=True):
        mount = Path(partition.mountpoint)
        if mount == own_path or own_path in mount.parents:
            raise MountInUnit(errno.EBUSY, f"{unit} holds the mount point {mount}")


def _mount_of(unit: Path) -> Path:
    path = Path(os.path.realpath(unit.parent))
    while not os.path.ismount(path):
        path = path.parent
    return path


# Trash dir choice -----


def _prepare(base: Path, unit: Path, dev: int) -> Path | None:
    """Return the usable trash subdirectory of the base, or None after a logged skip."""
    try:
        probe = base
        while not os.path.lexists(probe):
            probe = probe.parent
        if os.stat(probe).st_dev != dev:
            return None
        own_path = Path(os.path.realpath(unit.parent)) / unit.name
        if Path(os.path.realpath(base)).is_relative_to(own_path):
            log.warning(f"skipped trash dir {base}: it is inside the unit {unit}")
            return None
        trash = base / TRASH_NAME
        trash.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not os.access(trash, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "cannot write", str(trash))
    except OSError as error:
        log.warning(f"skipped trash dir {base}: {error}")
        return None
    return trash


# Rename -----


def _rename(unit: Path, before: os.stat_result, trash: Path) -> Path | None:
    """Rename the unit into the trash. Return the new path, or None on EXDEV."""
    target = trash / secrets.token_hex(8)
    try:
        return target if _rename_once(unit, target) else None
    except PermissionError:
        if stat.S_ISLNK(before.st_mode):
            raise
    mode = stat.S_IMODE(before.st_mode)
    _chmod_unit(unit, mode | stat.S_IRWXU)
    renamed = False
    try:
        renamed = _rename_once(unit, target)
    finally:
        if not renamed:
            with suppress(FileNotFoundError):
                _chmod_unit(unit, mode)
    return target if renamed else None


def _chmod_unit(unit: Path, mode: int) -> None:
    _chmod_nofollow(unit, mode)


def _rename_once(unit: Path, target: Path) -> bool:
    try:
        os.rename(unit, target)
    except OSError as error:
        if error.errno == errno.EXDEV:
            return False
        raise
    return True


# Delete -----

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
# The parent of the top path is only a dir_fd. O_SEARCH and O_PATH need search permission
# only. The fallback O_RDONLY (macOS) also needs read permission on the parent.
_OPEN_ROOT = (
    (getattr(os, "O_SEARCH", None) or getattr(os, "O_PATH", None) or os.O_RDONLY)
    | os.O_DIRECTORY
    | _CLOEXEC
)


@dataclass
class _Dir:
    fd: int
    name: str
    path: Path  # for messages only
    parent: int
    grant_parent: bool
    children: list[str]


def _delete(top: Path, *, in_trash: bool) -> None:
    """Delete the tree bottom up, relative to open directory fds.

    It never follows a symlink and never crosses a file system. A failure raises
    Leftover (MountInTrash for a mount) in the trash. In place it raises _InPlaceFailure
    (MountInUnit for a mount). A mode fix never reaches above the top path in place.
    """
    fail = Leftover if in_trash else _InPlaceFailure
    mount_error = MountInTrash if in_trash else MountInUnit
    try:
        root = os.open(top.parent, _OPEN_ROOT)
    except FileNotFoundError:
        return
    except OSError as error:
        raise fail(error.errno, f"{top.parent}: {error.strerror}") from error
    stack: list[_Dir] = []

    def visit(parent: int, name: str, path: Path, grant_parent: bool) -> None:
        """Delete a non-directory. Open a directory and push it."""
        parent_grant = (lambda: _fgrant(parent)) if grant_parent else None
        try:
            info = _attempt(lambda: os.lstat(name, dir_fd=parent), path, parent_grant, fail)
            if not stat.S_ISDIR(info.st_mode):
                _attempt(lambda: os.unlink(name, dir_fd=parent), path, parent_grant, fail)
                return
            if info.st_dev != dev:
                raise mount_error(errno.EBUSY, f"{path} is a mount point")
            own_grant = lambda: _grant_by_name(parent, name)
            fd = _attempt(lambda: os.open(name, _OPEN_DIR, dir_fd=parent), path, own_grant, fail)
        except FileNotFoundError:
            return
        try:
            if os.fstat(fd).st_dev != dev:
                raise mount_error(errno.EBUSY, f"{path} is a mount point")
            children = _attempt(lambda: _list(fd), path, lambda: _fgrant(fd), fail)
        except BaseException:
            os.close(fd)
            raise
        stack.append(_Dir(fd, name, path, parent, grant_parent, children))

    try:
        dev = os.fstat(root).st_dev  # the top path must be on the same file system as its parent
        visit(root, top.name, top, in_trash)
        while stack:
            current = stack[-1]
            if current.children:
                name = current.children.pop()
                visit(current.fd, name, current.path / name, True)
                continue
            stack.pop()
            os.close(current.fd)
            grant = (lambda d=current: _fgrant(d.parent)) if current.grant_parent else None
            with suppress(FileNotFoundError):
                _attempt(
                    lambda d=current: os.rmdir(d.name, dir_fd=d.parent),
                    current.path, grant, fail,
                )  # fmt: skip
    finally:
        for left in stack:
            os.close(left.fd)
        os.close(root)


def _list(fd: int) -> list[str]:
    with os.scandir(fd) as entries:
        return [entry.name for entry in entries]


def _attempt[T](op: Callable[[], T], path: Path, grant: Callable[[], None] | None, fail) -> T:
    """Run op. On PermissionError, run grant and retry once. Other errors become fail."""
    try:
        return op()
    except PermissionError:
        pass
    except FileNotFoundError:
        raise
    except OSError as error:
        raise fail(error.errno, f"{path}: {error.strerror}") from error
    try:
        if grant is not None:
            grant()
    except OSError as error:  # a failed grant is a failure, even for ENOENT
        raise fail(error.errno, f"{path}: {error.strerror}") from error
    try:
        return op()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise fail(error.errno, f"{path}: {error.strerror}") from error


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
