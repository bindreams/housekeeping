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

from housekeeping import log, platform
from housekeeping.config import Config
from housekeeping.platform import Dir
from housekeeping.platform._posix import _chmod_nofollow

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
        before = platform.lstat(unit)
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


def check_mounts(unit: Path) -> None:
    """Refuse a unit that is, or holds, a mount point. A symlink unit counts as the link."""
    own_path = Path(platform.canonical(str(unit)))
    for partition in psutil.disk_partitions(all=True):
        mount = Path(partition.mountpoint)
        if mount == own_path or own_path in mount.parents:
            raise MountInUnit(errno.EBUSY, f"{unit} holds the mount point {mount}")


def _mount_of(unit: Path) -> Path:
    path = Path(os.path.realpath(unit.parent))
    while not os.path.ismount(path):
        path = path.parent
    return path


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


@dataclass
class _Open:
    dir: Dir
    name: str
    parent: Dir
    children: list[str]


def _delete(top: Path, *, in_trash: bool) -> None:
    """Delete the tree bottom up, relative to open directories.

    It never follows a symlink and never crosses a file system. A failure raises
    Leftover (MountInTrash for a mount) in the trash. In place it raises _InPlaceFailure
    (MountInUnit for a mount). A mode fix never reaches above the top path in place.
    """
    fail = Leftover if in_trash else _InPlaceFailure
    mount_error = MountInTrash if in_trash else MountInUnit
    try:
        root = platform.open_dir(top.parent, grantable=in_trash)
    except FileNotFoundError:
        return
    except OSError as error:
        raise fail(error.errno, f"{top.parent}: {error.strerror}") from error
    stack: list[_Open] = []

    def visit(parent: Dir, name: str) -> None:
        """Delete a non-directory. Open a directory and push it."""
        path = parent.path / name
        try:
            info = _attempt(lambda: parent.lstat(name), path, parent.grant, fail)
            if not stat.S_ISDIR(info.st_mode):
                _attempt(lambda: parent.unlink(name), path, None, fail)
                return
            if info.st_dev != dev:
                raise mount_error(errno.EBUSY, f"{path} is a mount point")
            own_grant = lambda: parent.grant(name)
            child = _attempt(lambda: parent.open(name, info), path, own_grant, fail)
        except FileNotFoundError:
            return
        if child is None:
            raise fail(f"{path} was replaced during the delete")
        try:
            children = _attempt(child.names, path, child.grant, fail)
        except BaseException:
            child.close()
            raise
        stack.append(_Open(child, name, parent, children))

    with root:
        try:
            dev = root.stat().st_dev  # the top path must be on the same file system as its parent
            visit(root, top.name)
            while stack:
                current = stack[-1]
                if current.children:
                    visit(current.dir, current.children.pop())
                    continue
                stack.pop()
                current.dir.close()
                with suppress(FileNotFoundError):
                    _attempt(
                        lambda d=current: d.parent.rmdir(d.name),
                        current.dir.path, None, fail,
                    )  # fmt: skip
        finally:
            for left in stack:
                left.dir.close()


def _attempt[T](op: Callable[[], T], path: Path, grant: Callable[[], None] | None, fail) -> T:
    """Run op. With a grant, a PermissionError runs it and retries once. Errors become fail.

    FileNotFoundError from op passes through: the entry vanished.
    """
    try:
        return op()
    except FileNotFoundError:
        raise
    except PermissionError as error:
        if grant is None:
            raise fail(error.errno, f"{path}: {error.strerror}") from error
    except OSError as error:
        raise fail(error.errno, f"{path}: {error.strerror}") from error
    try:
        grant()
    except OSError as error:  # a failed grant is a failure, even for ENOENT
        raise fail(error.errno, f"{path}: {error.strerror}") from error
    try:
        return op()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise fail(error.errno, f"{path}: {error.strerror}") from error
