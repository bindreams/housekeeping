"""Find the archives that symlinks point to, for a chore that must keep what a link still uses.

A cache can hold archive directories (`archive-v*/<id>`) that symlinks in other directories
point to. Deleting an archive that a link names breaks the tool. So a walk lists the links, and
any doubt that the walk saw all of them means "references unknown": the chore keeps every archive.
"""

import errno
import fnmatch
import os
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from housekeeping import log, platform
from housekeeping.names import is_own
from housekeeping.platform import canonical

if TYPE_CHECKING:
    from housekeeping.reap import Context


class Doubt(Exception):
    """The walk cannot be sure that it saw every reference."""


class Archives:
    """The archive directories below `root`, which holds the `archive-v*` buckets.

    An archive is `root/<bucket>/<id>`. `root` is the directory as the chore spells it. A link
    target is compared with the real path of `root`, both in the on-disk spelling, so a root
    that is reached through a symlink or in another case still matches.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    @cached_property
    def _real_root(self) -> Path:
        """Not in `__init__`: an OSError belongs to the walk, where the caller expects one."""
        return Path(canonical(platform.realpath(self.root)))

    def archive_of(self, link: Path) -> Path | None:
        """The archive that the symlink points into, as `root/<bucket>/<id>`. None if it names none.

        The link itself is never followed. The directory part of the target resolves by real
        paths, as the kernel does it, and the last name is kept: a link to a symlink names that
        symlink. A path that is no symlink gives None, and so does one that `leads_away`. An
        OSError means that the target is not known, so the link may name any archive.
        """
        try:
            target = platform.readlink(link)
        except OSError as error:
            if error.errno == errno.EINVAL:  # not a symlink
                return None
            raise
        if self.leads_away(link):
            return None
        full = os.path.join(link.parent, target.rstrip("/") or "/")
        directory, name = os.path.split(full)
        if name in (".", ".."):
            resolved = Path(canonical(_resolve(full)))
        else:
            resolved = Path(canonical(os.path.join(_resolve(directory), name)))
        try:
            parts = resolved.relative_to(self._real_root).parts
        except ValueError:
            return None
        if len(parts) < 2 or not fnmatch.fnmatchcase(parts[0], "archive-v*"):
            return None
        return self.root / parts[0] / parts[1]

    def leads_away(self, link: Path) -> bool:
        """Whether the link may name an archive though `archive_of` gives None, by a name that
        cannot be compared. It opens nothing there, and neither may the caller."""
        return platform.leads_away(link, self._real_root)

    def walk(
        self,
        tops: Iterable[Path],
        *,
        into: dict[Path, list[Path]] | None = None,
        gone: Collection[Path] = (),
        other: Callable[[Path], None] | None = None,
    ) -> dict[Path, list[Path]]:
        """Add to `into` each archive that a symlink below a top names, with its links. Return `into`.

        The walk uses lstat and never enters a symlink. A top must be a real directory. A path in
        `gone`, with everything below it, is skipped: it went, or in a dry run would go. So is an
        entry that `is_own` names: no tool uses it again.
        A symlink that names no archive goes to `other`, which may raise `Doubt`, or ignore the
        link when the caller only collects archives. Without `other` it is a doubt. An OSError
        is raised as it is.
        """
        found = defaultdict(list) if into is None else into
        stack = list(tops)
        while stack:
            with platform.scandir(stack.pop()) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
            for entry in entries:
                path = Path(entry.path)
                if path in gone or is_own(entry.name):
                    continue
                if entry.is_symlink():
                    if (archive := self.archive_of(path)) is not None:
                        found.setdefault(archive, []).append(path)
                    elif other is None:
                        raise Doubt(f"{path} is a symlink that points outside the archives")
                    else:
                        other(path)
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
        return found

    def check_names(self, found: Iterable[Path], listed: Iterable[Path]) -> None:
        """Raise `Doubt` for a found archive that exists but is not in `listed`.

        A file system can find a link target under another name than the directory has, so an
        archive that `listed` lacks might be in use. A dangling link is no doubt.
        """
        known = set(listed)
        for archive in found:
            if archive in known:
                continue
            try:
                platform.lstat(archive)
            except (FileNotFoundError, NotADirectoryError):
                continue
            raise Doubt(f"{archive} exists, but no archive directory has exactly that name")


def _resolve(path: str) -> str:
    """The real path. What is missing, or lies behind a loop of links, stays as it is spelled.

    Raises OSError when a part cannot be looked up: a link behind it may lead anywhere.
    """
    try:
        return platform.realpath(path, strict=True)
    except (FileNotFoundError, NotADirectoryError):
        return platform.realpath(path)
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        return platform.realpath(path)


def unless_in_doubt[T](ctx: "Context", name: str, scan: Callable[[], T]) -> T | None:
    """The result of `scan`, or None with one message when the references are unknown.

    A `Doubt` is a warning. An OSError is an error in `ctx`: the walk could not read a directory.
    The context counts a path that already failed in this run once. Either way the chore keeps
    every archive.
    """
    try:
        return scan()
    except Doubt as doubt:
        log.warning(f"{name}: the archive references are unknown, so no archive goes: {doubt}")
    except OSError as error:
        ctx.fail(
            f"{name}: the archive references are unknown, so no archive goes: {error}",
            error.filename,
        )
    return None
