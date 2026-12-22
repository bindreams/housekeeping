"""Units: the things a chore deletes as one piece."""

import errno
import fnmatch
import os
import re
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from housekeeping import log, platform
from housekeeping.errors import Errors

if TYPE_CHECKING:
    from housekeeping.reap import Context

TRASH_NAME = ".housekeeping-trash"
SIBLING_PREFIX = f"{TRASH_NAME}-"
CLAIMED_SUFFIX = "-claimed"
_SIBLING = re.compile(re.escape(SIBLING_PREFIX) + f"[0-9a-f]{{16}}({CLAIMED_SUFFIX})?")

_reported: set[Path] = set()  # symlinks already warned about in this run


def warn_symlink(path: Path) -> None:
    """Warn that the chore skips the symlink `path`, once per run."""
    if path not in _reported:
        _reported.add(path)
        log.warning(f"{path} is a symlink, so the chore skips it")


def is_sibling(name: str) -> bool:
    """True for the exact name of a unit that `trash.remove` deletes in place, also once claimed."""
    return _SIBLING.fullmatch(name) is not None


def is_own(name: str) -> bool:
    """True for the exact name of a trash directory or of a sibling.

    Such an entry belongs to `trash.purge`. So it is no unit, and neither its contents nor its
    times say anything about the units beside it or around it.
    """
    return name == TRASH_NAME or is_sibling(name)


@dataclass(frozen=True)
class Group:
    """Paths that go together. They are deleted in this order. The first one names the group."""

    members: tuple[Path, ...]

    def __post_init__(self) -> None:
        if not self.members:
            raise ValueError("A group needs at least one member.")


Unit = Path | Group | str  # str: an opaque key; the chore supplies evidence and delete


def key(unit: Unit) -> str:
    """The name of the unit in the state file and in log lines."""
    if isinstance(unit, Group):
        return str(unit.members[0])
    return str(unit)


def members(unit: Unit) -> tuple[Path, ...]:
    """The paths of the unit. An opaque unit has none."""
    if isinstance(unit, Group):
        return unit.members
    if isinstance(unit, Path):
        return (unit,)
    return ()


def resolve_root(root: Path) -> Path:
    """The real path of a cache root. A chore resolves each root once and works below the result.

    A root that is a symlink gets one debug line. A missing path, or a symlink that dangles,
    resolves as far as it can, so the chore sees a missing root.
    """
    resolved = Path(os.path.realpath(root))
    if platform.is_link(root):
        log.debug(f"{root} resolves to {resolved}")
    return resolved


def children(
    root: Path,
    *,
    dirs_only: bool = False,
    skip: Collection[str] = (),
    errors: Errors | None = None,
) -> list[Path]:
    return at_depth(root, 1, dirs_only=dirs_only, skip=skip, errors=errors)


def at_depth(
    root: Path,
    depth: int,
    *,
    dirs_only: bool = False,
    skip: Collection[str] = (),
    errors: Errors | None = None,
) -> list[Path]:
    """The entries `depth` levels below the root, sorted.

    The walk uses lstat and never enters a symlink. A symlink at the target depth is a unit.
    Any other symlink is skipped, with one warning per path and run.
    An entry that `is_own` names is never listed or entered.
    `skip` holds fnmatch patterns for names, matched at every level that the walk enters.
    With `dirs_only`, only real directories count as units.
    A missing root gives []. Another OSError skips that subtree and goes to `errors`, which logs
    it if it announces. Without `errors` it is logged here. `errors` gets every failure of this
    walk, whatever else the run reported before.
    """
    assert depth >= 1
    walk = _Walk(dirs_only, tuple(skip), errors)
    walk.visit(Path(root), depth)
    return sorted(walk.found)


class _Walk:
    def __init__(self, dirs_only: bool, skip: tuple[str, ...], errors: Errors | None) -> None:
        self.dirs_only = dirs_only
        self.skip = skip
        self.errors = errors
        self.found: list[Path] = []

    def fail(self, error: OSError) -> None:
        if self.errors is None:
            log.error(str(error))
        else:
            self.errors.add(str(error), error.filename)

    def visit(self, top: Path, depth: int) -> None:
        try:
            with platform.scandir(top) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as error:
            self.fail(error)
            return
        for entry in entries:
            if is_own(entry.name):
                continue
            if any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in self.skip):
                continue
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except FileNotFoundError:
                continue
            except OSError as error:
                self.fail(error)
                continue
            if stat.S_ISLNK(mode) and (depth > 1 or self.dirs_only):
                warn_symlink(top / entry.name)
            elif depth == 1:
                if not self.dirs_only or stat.S_ISDIR(mode):
                    self.found.append(top / entry.name)
            elif stat.S_ISDIR(mode):
                self.visit(top / entry.name, depth - 1)


class Unreadable(Exception):
    """A path has an unknown state: its lstat failed for a reason other than a missing path.

    The guard has reported the failure through `ctx.fail`.
    """


class Guard:
    """Looks at paths by lstat. It reports each symlink and each failure once per run.

    A missing path (ENOENT, ENOTDIR) is None without a word. A symlink is warned about and is
    None. Any other OSError goes to `ctx.fail` and is None, or, with `raises`, raises `Unreadable`
    after it has been reported: the caller opts in where it must tell "unknown" from "missing".
    Every guard, `children` and `at_depth` share the symlink record, and `ctx.errors` counts a
    failing path once, so each appears once in a run, whoever finds it first.
    """

    def __init__(self, ctx: "Context", *, raises: bool = False) -> None:
        self.ctx = ctx
        self.raises = raises

    def mode(self, path: Path, *, foreign: bool = False, raises: bool = False) -> int | None:
        """The st_mode of `path` by lstat, also of a symlink. None if it is missing or unknown.

        `raises` asks for `Unreadable` on an unknown state, for this call, as the guard's own
        `raises` does for every call.

        A `foreign` path comes from text that the chore does not own. If the OS cannot look it
        up (a name that is too long, a symlink loop), the text names no usable path, and the
        result is None with a debug line, not an error.
        """
        return self._look(path, foreign, raises)[0]

    def _look(
        self, path: Path, foreign: bool = False, raises: bool = False
    ) -> tuple[int | None, bool]:
        """The mode, and whether the state is known. A missing path is known."""
        try:
            return platform.lstat(path).st_mode, True
        except (FileNotFoundError, NotADirectoryError):
            return None, True
        except OSError as error:
            if foreign and error.errno in (errno.ENAMETOOLONG, errno.ELOOP):
                log.debug(f"{path}: {error.strerror}, so it names no usable path")
                return None, True
            self.ctx.fail(f"{path}: {error}", path)
            if raises or self.raises:
                raise Unreadable from error
            return None, False

    def kind(self, path: Path) -> int | None:
        """The file type of `path` (`stat.S_IFDIR`, `stat.S_IFREG`, ...). None for a symlink, which is warned about."""
        mode = self.mode(path)
        if mode is None:
            return None
        if stat.S_ISLNK(mode):
            warn_symlink(path)
            return None
        return stat.S_IFMT(mode)

    def dir_or_missing(self, path: Path) -> bool:
        """True if `path` is a real directory or is missing. A path that stops the chore gives False.

        That is a symlink (warned about), a path of another kind, and an unknown state (reported,
        or raised with `raises`).
        """
        mode, known = self._look(path)
        if not known:
            return False
        if mode is None:
            return True
        if stat.S_ISLNK(mode):
            warn_symlink(path)
            return False
        return stat.S_ISDIR(mode)

    def real_dir(self, base: Path, *names: str) -> Path | None:
        """The path below `base`, if `base` and each part below it are real directories.

        A missing part gives None without a warning, and so does a part that is no directory.
        """
        for path in (base, *(base.joinpath(*names[: i + 1]) for i in range(len(names)))):
            if self.kind(path) != stat.S_IFDIR:
                return None
        return path
