"""Units: the things a chore deletes as one piece."""

import fnmatch
import os
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from housekeeping import log

_warned: set[Path] = set()  # symlinks already reported in this run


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
    if os.path.islink(root):
        log.debug(f"{root} resolves to {resolved}")
    return resolved


def children(
    root: Path,
    *,
    dirs_only: bool = False,
    skip: Collection[str] = (),
    errors: list[str] | None = None,
) -> list[Path]:
    return at_depth(root, 1, dirs_only=dirs_only, skip=skip, errors=errors)


def at_depth(
    root: Path,
    depth: int,
    *,
    dirs_only: bool = False,
    skip: Collection[str] = (),
    errors: list[str] | None = None,
) -> list[Path]:
    """The entries `depth` levels below the root, sorted.

    The walk uses lstat and never enters a symlink. A symlink at the target depth is a unit.
    Any other symlink is skipped, with one warning per path and run.
    `skip` holds fnmatch patterns for names, matched at every level that the walk enters.
    With `dirs_only`, only real directories count as units.
    A missing root gives []. Another OSError skips that subtree, is logged, and goes to `errors`.
    """
    assert depth >= 1
    walk = _Walk(dirs_only, tuple(skip), errors)
    walk.visit(Path(root), depth)
    return sorted(walk.found)


class _Walk:
    def __init__(self, dirs_only: bool, skip: tuple[str, ...], errors: list[str] | None) -> None:
        self.dirs_only = dirs_only
        self.skip = skip
        self.errors = errors
        self.found: list[Path] = []

    def fail(self, error: OSError) -> None:
        log.error(str(error))
        if self.errors is not None:
            self.errors.append(str(error))

    def visit(self, top: Path, depth: int) -> None:
        try:
            with os.scandir(top) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as error:
            self.fail(error)
            return
        for entry in entries:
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
                self.warn_skipped(top / entry.name)
            elif depth == 1:
                if not self.dirs_only or stat.S_ISDIR(mode):
                    self.found.append(top / entry.name)
            elif stat.S_ISDIR(mode):
                self.visit(top / entry.name, depth - 1)

    @staticmethod
    def warn_skipped(path: Path) -> None:
        if path not in _warned:
            _warned.add(path)
            log.warning(f"{path} is a symlink, so the chore skips it")
