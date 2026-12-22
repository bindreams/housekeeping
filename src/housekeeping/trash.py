"""Remove a unit: move all of it out of the way, then delete it.

Each member is renamed into a trash dir on its file system, or to a sibling in its own parent
when there is none. The rename is atomic, so a tool never sees half a member. Nothing is deleted
before every member has moved, so a refused member leaves the whole unit in place.
"""

import errno
import os
import re
import secrets
import stat
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path

import psutil

from housekeeping import journal, log, platform
from housekeeping.config import Config
from housekeeping.platform import Dir
from housekeeping.units import Group, members

TRASH_NAME = ".housekeeping-trash"
_ENTRY_NAME = re.compile(r"[0-9a-f]{16}")


class MountInUnit(OSError):
    """The unit holds a mount point. Nothing has changed."""


class Vanished(FileNotFoundError):
    """No member of the unit exists. Another FileNotFoundError is a failure."""


class Leftover(OSError):
    """Members left their paths, but a moved entry is not fully deleted or could not go back.

    As `remove` raises it, `removed` holds the indices of the members that left their paths, and
    `others` the further errors. The next purge deletes what is left.
    """

    removed: tuple[int, ...] = ()
    others: tuple[OSError, ...] = ()


class MountInTrash(Leftover):
    """The delete walk found a mount point inside a moved entry. The entry stays."""


class _NoTrashDir(OSError):
    """No trash dir fits a member, and in_place is off."""


@dataclass(frozen=True)
class RemoveOutcome:
    """`removed`: the indices of the members removed. The others had vanished.

    `kept`: nothing changed, because in_place is off and no trash dir fits.
    """

    removed: tuple[int, ...]
    kept: bool


@dataclass(frozen=True)
class _Moved:
    index: int
    path: Path
    entry: Path
    in_trash: bool  # False: the entry is a sibling


def remove(unit: Path | Group, config: Config, *, in_place: bool = True) -> RemoveOutcome:
    """Move every member of the unit away, then delete them.

    When a member cannot move, the moved ones go back in reverse order and its error is raised,
    InUse among them. The first one that cannot go back ends that: it and the ones before it are
    deleted, and Leftover is raised. So a member listed before what it points to never comes
    back without it. Raises Vanished when no member exists.
    """
    paths = members(unit)
    for path in paths:
        check_mounts(path)
    errors: list[OSError] = []
    with ExitStack() as siblings:
        moved: list[_Moved] = []
        try:
            for index, path in enumerate(paths):
                try:
                    entry, in_trash = _move_away(path, paths, config, siblings, in_place=in_place)
                except FileNotFoundError:
                    if os.path.lexists(path):
                        raise
                    continue
                moved.append(_Moved(index, path, entry, in_trash))
        except OSError as error:
            refusal = _roll_back(moved)
            kept = isinstance(error, _NoTrashDir)
            if refusal is None:
                if kept:
                    return RemoveOutcome((), kept=True)
                raise
            errors += [refusal] if kept else [refusal, error]
        if not moved:
            raise Vanished(errno.ENOENT, os.strerror(errno.ENOENT), str(paths[0]))
        for member in moved:
            try:
                _delete(member.entry, grantable=member.in_trash)
            except Leftover as error:
                errors.append(error)
            else:
                if not member.in_trash:
                    log.info(f"deleted in place: no trash dir on {_mount_of(member.path)}")
    removed = tuple(member.index for member in moved)
    if errors:
        first, *others = errors
        assert isinstance(first, Leftover)
        first.removed, first.others = removed, tuple(others)
        raise first
    return RemoveOutcome(removed, kept=False)


def _move_away(
    path: Path, unit: tuple[Path, ...], config: Config, siblings: ExitStack, *, in_place: bool
) -> tuple[Path, bool]:
    """Move one member of the unit. Return where it is now, and whether that is in a trash dir."""
    dev = platform.lstat(path).st_dev
    for base in config.trash_dirs:
        trash = _prepare(base, unit, dev)
        if trash is None:
            continue
        entry = trash / secrets.token_hex(8)
        try:
            platform.move(path, entry)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            continue
        return entry, True
    if not in_place:
        raise _NoTrashDir
    entry = siblings.enter_context(journal.sibling(path))
    platform.move(path, entry)
    return entry, False


def _roll_back(moved: list[_Moved]) -> Leftover | None:
    """Move the members back, last first, and drop each from the list. Return what ended it."""
    while moved:
        last = moved[-1]
        try:
            platform.move_back(last.entry, last.path)
        except OSError as error:
            return Leftover(error.errno, f"{last.path} cannot move back: {error.strerror}")
        moved.pop()
    return None


def purge(config: Config) -> list[str]:
    """Empty the own entries of every trash dir, and delete the siblings in the journal.

    Return one message per failure; do not log it.
    """
    errors: list[str] = []
    for base in config.trash_dirs:
        for entry in _own_entries(base / TRASH_NAME, errors):
            try:
                check_mounts(entry)
                _delete(entry, grantable=True)
            except OSError as error:
                errors.append(str(error))
    for entry in _own_entries(journal.directory(), errors):
        try:
            with journal.claim(entry) as sibling:
                if sibling is not None:
                    check_mounts(sibling)
                    _delete(sibling, grantable=False)
        except OSError as error:
            errors.append(str(error))
    return errors


def _own_entries(directory: Path, errors: list[str]) -> list[Path]:
    try:
        names = os.listdir(directory)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        errors.append(str(error))
        return []
    return [directory / name for name in sorted(names) if _ENTRY_NAME.fullmatch(name)]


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


def _prepare(base: Path, unit: tuple[Path, ...], dev: int) -> Path | None:
    """Return the usable trash subdirectory of the base, or None after a logged skip."""
    try:
        probe = base
        while not os.path.lexists(probe):
            probe = probe.parent
        if os.stat(probe).st_dev != dev:
            return None
        real_base = Path(os.path.realpath(base))
        for member in unit:
            if real_base.is_relative_to(Path(os.path.realpath(member.parent)) / member.name):
                log.warning(f"skipped trash dir {base}: it is inside the unit {member}")
                return None
        trash = base / TRASH_NAME
        trash.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not os.access(trash, os.W_OK | os.X_OK):
            raise PermissionError(errno.EACCES, "cannot write", str(trash))
    except OSError as error:
        log.warning(f"skipped trash dir {base}: {error}")
        return None
    return trash


@dataclass
class _Open:
    dir: Dir
    name: str
    parent: Dir
    children: list[str]


def _delete(top: Path, *, grantable: bool) -> None:
    """Delete the tree bottom up, relative to open directories.

    It never follows a symlink and never crosses a file system. A failure raises
    Leftover (MountInTrash for a mount). The mode of the directory that holds the top path
    changes only if that is `grantable`.
    """
    try:
        root = platform.open_dir(top.parent, grantable=grantable)
    except FileNotFoundError:
        return
    except OSError as error:
        raise Leftover(error.errno, f"{top.parent}: {error.strerror}") from error
    stack: list[_Open] = []

    def visit(parent: Dir, name: str) -> None:
        """Delete a non-directory. Open a directory and push it."""
        path = parent.path / name
        try:
            info = _attempt(lambda: parent.lstat(name), path, parent.grant)
            if not stat.S_ISDIR(info.st_mode):
                _attempt(lambda: parent.unlink(name), path, None)
                return
            if info.st_dev != dev:
                raise MountInTrash(errno.EBUSY, f"{path} is a mount point")
            own_grant = lambda: parent.grant(name)
            child = _attempt(lambda: parent.open(name, info), path, own_grant)
        except FileNotFoundError:
            return
        if child is None:
            raise Leftover(f"{path} was replaced during the delete")
        try:
            children = _attempt(child.names, path, child.grant)
        except BaseException:
            child.close()
            raise
        stack.append(_Open(child, name, parent, children))

    with root:
        try:
            # The top path must be on the same file system as its parent.
            dev = _attempt(root.stat, top.parent, None).st_dev
            visit(root, top.name)
            while stack:
                current = stack[-1]
                if current.children:
                    visit(current.dir, current.children.pop())
                    continue
                stack.pop()
                current.dir.close()
                with suppress(FileNotFoundError):
                    _attempt(lambda d=current: d.parent.rmdir(d.name), current.dir.path, None)
        finally:
            for left in stack:
                left.dir.close()


def _attempt[T](op: Callable[[], T], path: Path, grant: Callable[[], None] | None) -> T:
    """Run op. With a grant, a PermissionError runs it and retries once. Errors become Leftover.

    FileNotFoundError from op passes through: the entry vanished.
    """
    try:
        return op()
    except FileNotFoundError:
        raise
    except PermissionError as error:
        if grant is None:
            raise Leftover(error.errno, f"{path}: {error.strerror}") from error
    except OSError as error:
        raise Leftover(error.errno, f"{path}: {error.strerror}") from error
    try:
        grant()
    except OSError as error:  # a failed grant is a failure, even for ENOENT
        raise Leftover(error.errno, f"{path}: {error.strerror}") from error
    try:
        return op()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise Leftover(error.errno, f"{path}: {error.strerror}") from error
