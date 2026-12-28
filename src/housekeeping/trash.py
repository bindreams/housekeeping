"""Remove a unit: move all of it out of the way, then delete it.

Each member is renamed into a trash dir on its file system, or to a sibling in its own parent
when there is none. The rename is atomic, so a tool never sees half a member. Nothing is deleted
before every member has moved, so a refused member leaves the whole unit in place.

`purge` deletes the entries that a failed or killed delete left. Another run may still use such an
entry, so `purge` first claims it with a rename. Whoever renames an entry first owns it: a
rollback finds a claimed entry gone, and never brings back a unit that is partly deleted.
A claim happens once. No rollback knows a claimed name, so every later purge deletes the entry
under that name. Another rename would change the times of the directory around it every night, and
keep a unit that contains it in use for good.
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

from housekeeping import log, platform, sibling_dirs
from housekeeping.config import Config
from housekeeping.names import CLAIMED_SUFFIX, SIBLING_PREFIX, TRASH_NAME, is_sibling
from housekeeping.platform import Dir, InUse
from housekeeping.units import Group, members

_ENTRY_NAME = re.compile(f"[0-9a-f]{{16}}({CLAIMED_SUFFIX})?")


class MountInUnit(OSError):
    """The unit holds a mount point. Nothing has changed."""


class Vanished(FileNotFoundError):
    """No member of the unit exists. Another FileNotFoundError is a failure."""


class Leftover(OSError):
    """Members left their paths, but a moved entry is not fully deleted or could not go back.

    As `remove` raises it, `removed` holds the indices of the members that left their paths,
    `refusal` the error that kept a member from moving, and `others` the further leftovers. The
    next purge deletes what is left.
    """

    removed: tuple[int, ...] = ()
    refusal: OSError | None = None
    others: tuple["Leftover", ...] = ()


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
    path: Path  # where it was, its parent resolved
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
    leftover: Leftover | None = None  # the first; it carries the others
    others: list[Leftover] = []
    refusal: OSError | None = None
    moved: list[_Moved] = []
    try:
        for index, path in enumerate(paths):
            try:
                moved.append(_move_away(index, paths, config, in_place=in_place))
            except FileNotFoundError:
                if _may_exist(path):
                    raise
    except OSError as error:
        leftover = _roll_back(moved)
        if leftover is None:
            if isinstance(error, _NoTrashDir):
                return RemoveOutcome((), kept=True)
            raise
        refusal = error
    if not moved:
        raise Vanished(errno.ENOENT, os.strerror(errno.ENOENT), str(paths[0]))
    for member in moved:
        try:
            _delete(member.entry, grantable=member.in_trash)
        except InUse as error:
            log.info(f"{member.entry} is open elsewhere, so a later purge deletes it: {error}")
        except Leftover as error:
            if leftover is None:
                leftover = error
            else:
                others.append(error)
        else:
            if not member.in_trash:
                log.info(f"deleted in place: no trash dir on {_mount_of(member.path)}")
    removed = tuple(member.index for member in moved)
    if leftover is not None:
        leftover.removed, leftover.refusal, leftover.others = removed, refusal, tuple(others)
        raise leftover
    return RemoveOutcome(removed, kept=False)


def _may_exist(path: Path) -> bool:
    try:
        platform.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:  # a refused look does not say that it is gone
        return True
    return True


def _move_away(index: int, unit: tuple[Path, ...], config: Config, *, in_place: bool) -> _Moved:
    """Move one member of the unit into a trash dir, or to a sibling.

    Its parent is resolved once. A symlink above it that changes later has no effect on the
    move back or the delete, and the record leads to the directory that holds the sibling.
    """
    member = unit[index]
    dev = platform.lstat(member).st_dev
    parent = Path(platform.realpath(member.parent, strict=True))
    path = parent / member.name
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
        return _Moved(index, path, entry, in_trash=True)
    if not in_place:
        raise _NoTrashDir(f"no trash dir on the file system of {member}")
    sibling_dirs.remember(parent)
    entry = parent / f"{SIBLING_PREFIX}{secrets.token_hex(8)}"
    platform.move(path, entry)
    return _Moved(index, path, entry, in_trash=False)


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
    """Delete the own entries of every trash dir, and the siblings in every recorded directory.

    Return one message per failure; do not log it.
    """
    errors: list[str] = []
    for base in config.trash_dirs:
        _purge_directory(base / TRASH_NAME, errors)
    try:
        records = sibling_dirs.records()
    except OSError as error:
        errors.append(str(error))
        records = []
    for record in records:
        try:
            directory = sibling_dirs.recorded(record)
        except FileNotFoundError:
            continue  # the user deleted it meanwhile
        except OSError as error:
            errors.append(f"{record}: {error}")
        else:
            _purge_directory(directory, errors, record)
    return errors


def _purge_directory(directory: Path, errors: list[str], record: Path | None = None) -> None:
    """Delete the own entries of a trash dir, or with a record, the siblings in a directory."""
    is_entry = _ENTRY_NAME.fullmatch if record is None else is_sibling
    grantable = record is None
    try:
        with platform.scandir(directory) as scan:
            names = [entry.name for entry in scan]
    except (FileNotFoundError, NotADirectoryError):
        if record is not None:
            log.debug(f"{directory} is missing, so it is not purged. {record} records it")
        return
    except OSError as error:
        errors.append(str(error) if record is None else f"{error}, recorded in {record}")
        return
    for name in sorted(names):
        if not is_entry(name):
            continue
        try:
            claimed = _claim(directory / name, grantable=grantable)
            if claimed is not None:
                _delete(claimed, grantable=grantable)
        except InUse as error:
            log.debug(f"{directory / name} is open elsewhere, so it is skipped: {error}")
        except OSError as error:
            errors.append(str(error))


def _claim(entry: Path, *, grantable: bool) -> Path | None:
    """Give the entry its claimed name, unless it has one, and return its path.

    None: it belongs to another run.
    """
    try:
        check_mounts(entry)
        if entry.name.endswith(CLAIMED_SUFFIX):
            return entry
        claimed = entry.with_name(entry.name + CLAIMED_SUFFIX)
        with platform.open_dir(entry.parent, grantable=grantable) as parent:
            _attempt(lambda: platform.move(entry, claimed), entry, parent.grant)
    except (FileNotFoundError, InUse) as error:
        log.debug(f"{entry} belongs to another run, so it is skipped: {error}")
        return None
    return claimed


def check_mounts(unit: Path) -> None:
    """Refuse a unit that is, or holds, a mount point. A symlink unit counts as the link."""
    own_path = Path(platform.canonical(str(unit)))
    for mount in platform.mount_points():
        if mount == own_path or own_path in mount.parents:
            raise MountInUnit(errno.EBUSY, f"{unit} holds the mount point {mount}")


def _mount_of(unit: Path) -> Path:
    path = Path(platform.realpath(unit.parent))
    while not os.path.ismount(path):
        path = path.parent
    return path


def _prepare(base: Path, unit: tuple[Path, ...], dev: int) -> Path | None:
    """Return the usable trash subdirectory of the base, or None after a logged skip."""
    try:
        probe = base
        while not os.path.lexists(probe):
            if probe == probe.parent:  # the root: a drive or a share that is not connected
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(probe))
            probe = probe.parent
        if os.stat(probe).st_dev != dev:
            return None
        real_base = Path(platform.realpath(base))
        for member in unit:
            if real_base.is_relative_to(Path(platform.realpath(member.parent)) / member.name):
                log.warning(f"skipped trash dir {base}: it is inside the unit {member}")
                return None
        trash = base / TRASH_NAME
        trash.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not platform.writable(trash):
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
    Leftover (MountInTrash for a mount), but InUse when a process keeps an entry to itself: another
    purge that deletes the same tree, or a scanner. The mode of the directory that holds the top path
    changes only if that is `grantable`.
    """
    try:
        root = platform.open_dir(top.parent, grantable=grantable)
    except FileNotFoundError:
        return
    except InUse:
        raise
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
            if child is None:
                raise Leftover(f"{path} was replaced during the delete")
            try:
                children = _attempt(child.names, path, child.grant)
            except BaseException:
                child.close()
                raise
        except FileNotFoundError:
            return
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

    From op, FileNotFoundError passes through: the entry vanished. So does InUse.
    """
    try:
        return op()
    except (FileNotFoundError, InUse):
        raise
    except PermissionError as error:
        if grant is None:
            raise Leftover(error.errno, f"{path}: {error.strerror}") from error
    except OSError as error:
        raise Leftover(error.errno, f"{path}: {error.strerror}") from error
    refused: OSError | None = None
    try:
        grant()
    except OSError as error:  # even ENOENT can be a failure, so only op tells what vanished
        refused = error
    try:
        return op()
    except (FileNotFoundError, InUse):
        raise
    except OSError as error:
        cause = refused or error
        raise Leftover(cause.errno, f"{path}: {cause.strerror}") from cause
