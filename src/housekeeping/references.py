"""Find the archives that pointers name, for a chore that must keep what a pointer still uses.

A cache can hold archive directories (`archive-v*/<id>`) that pointers in other directories name.
A pointer is a symlink, or a pointer file: uv on Windows writes a small file with the text
`archive-v0/<id>` instead (`Cache::create_link` in uv's `crates/uv-cache/src/lib.rs`, the same in
0.12.23, 0.13.4 and 0.14.0). Deleting an archive that a pointer names breaks the tool. So a walk
lists the pointers, and any doubt that the walk saw all of them means "references unknown": the
chore keeps every archive.

The chores for uv and for prek, which has a uv cache of its own, share `list_uv_cache` and
`Archives.in_uv_cache`.

An archive can itself hold a virtual environment (`uv run --with`, `uvx`), whose links name other
archives.
"""

import errno
import fnmatch
import os
import re
import stat
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from housekeeping import log, platform
from housekeeping.errors import Errors
from housekeeping.files import read_up_to
from housekeeping.names import is_own
from housekeeping.platform import canonical
from housekeeping.units import children, warn_symlink

if TYPE_CHECKING:
    from housekeeping.reap import Context


# The names that the root of a uv cache has for its buckets.
ENVIRONMENTS = "environments-v*"
SDISTS = "sdists-v*"
POINTER_BUCKETS = ("wheels-v*", SDISTS, ENVIRONMENTS)
ARCHIVES = "archive-v*"
FILES = "files-v*"

_POINTER = re.compile(rb"(archive-v[0-9]+)/([A-Za-z0-9_-]+)")
_MAX_POINTER_BYTES = 64  # bounds the read: a longer file is a doubt
# uv never looks for a pointer in a file with such an extension.
_NO_POINTER = (".lock", ".whl", ".http", ".rev", ".msgpack")
# uv writes the first one into an environment before anything else and removes the second one last.
_ENVIRONMENT_MARKS = ("CACHEDIR.TAG", "pyvenv.cfg")


class Doubt(Exception):
    """The walk cannot be sure that it saw every reference."""


@dataclass
class UvCache:
    """The pointers and archives of a uv cache, and what depends on them, as `list_uv_cache` found it."""

    buckets: list[Path] = field(default_factory=list)  # the real directories that hold pointers
    environments: list[Path] = field(default_factory=list)  # directly in an environments bucket
    groups: list[Path] = field(default_factory=list)  # the other real directories there
    links: list[Path] = field(default_factory=list)  # the symlinks there
    archives: list[Path] = field(default_factory=list)  # the real directories in archive buckets
    files: list[Path] = field(default_factory=list)  # the real directories that hold file objects
    doubt: Doubt | OSError | None = None  # the first reason why a pointer may be missing here


def list_uv_cache(root: Path, *, errors: Errors, gone: Collection[Path] = ()) -> UvCache:
    """List the uv cache at `root`, without the environments and groups in `gone`.

    What cannot be read does not end the listing. When it can hide a pointer, it is the `doubt`,
    which `Archives.in_uv_cache` raises. `errors` gets each failure to read.
    """
    found = UvCache()

    def doubt(reason: Doubt | OSError) -> None:
        found.doubt = found.doubt or reason

    def unreadable(error: OSError) -> None:
        errors.add(str(error), error.filename)
        doubt(error)

    try:
        with platform.scandir(root) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
    except (FileNotFoundError, NotADirectoryError):
        return found
    except OSError as error:
        unreadable(error)
        return found
    for entry in entries:
        path = root / entry.name
        holds_pointers = _matches(entry.name, *POINTER_BUCKETS)
        if not holds_pointers and not _matches(entry.name, ARCHIVES, FILES):
            continue
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            unreadable(error)
            continue
        if stat.S_ISLNK(mode):
            if holds_pointers:
                doubt(Doubt(f"{path} is a symlink"))
            else:
                warn_symlink(path)
        elif stat.S_ISDIR(mode):
            if holds_pointers:
                found.buckets.append(path)
            elif _matches(entry.name, FILES):
                found.files.append(path)
            else:
                found.archives += children(path, dirs_only=True, errors=errors)
    for bucket in found.buckets:
        if not _matches(bucket.name, ENVIRONMENTS):
            continue
        for path in children(bucket, errors=errors):
            if path in gone:
                continue
            try:
                mode = platform.lstat(path).st_mode
                if stat.S_ISLNK(mode):
                    found.links.append(path)
                elif stat.S_ISDIR(mode):
                    (found.environments if is_environment(path) else found.groups).append(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                unreadable(error)
    return found


def _matches(name: str, *patterns: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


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

    def archive_of(self, path: Path) -> Path | None:
        """The archive that a symlink or a pointer file names, as `root/<bucket>/<id>`, or None.

        A symlink is never followed. The directory part of its target resolves by real paths, as
        the kernel does it, and the last name is kept: a link to a symlink names that symlink. A
        link that names no archive or `leads_away` gives None.

        A regular file below `root` must be a pointer file, or it raises `Doubt`. Directly in a
        bucket, where uv writes no pointer, a file that is none gives None. So does a file where
        no pointer can be: with a name that uv skips or a leading dot, or in an unpacked source
        distribution. Anything else gives None.

        An OSError means that the target is not known, so the path may name any archive.
        """
        try:
            target = platform.readlink(path)
        except OSError as error:
            if error.errno == errno.EINVAL:  # not a symlink
                return self._named_in(path) if self._can_hold_pointers(path.parent) else None
            raise
        return self._named_by(path, target)

    def _named_by(self, link: Path, target: str) -> Path | None:
        """The archive that the symlink `link` with the given target points into."""
        if self.leads_away(link):
            return None
        full = os.path.join(link.parent, target.rstrip("/") or "/")
        directory, name = os.path.split(full)
        if name in (".", ".."):
            resolved = Path(canonical(_resolve(full)))
        else:
            resolved = Path(canonical(os.path.join(_resolve(directory), name)))
        return self._archive_at(resolved)

    def _archive_at(self, real: Path) -> Path | None:
        """The archive that is or holds the real path `real`, as `root/<bucket>/<id>`."""
        try:
            parts = real.relative_to(self._real_root).parts
        except ValueError:
            return None
        if len(parts) < 2 or not _matches(parts[0], ARCHIVES):
            return None
        return self.root / parts[0] / parts[1]

    def _named_in(self, path: Path) -> Path | None:
        """The archive that a file names. `Doubt` for a file that should be a pointer and is none.

        uv (0.12.23 and 0.14.0) writes no pointer directly into a bucket. One there still counts,
        and None for any other file there.
        """
        if path.name.startswith(".") or path.name.lower().endswith(_NO_POINTER):
            return None
        if not stat.S_ISREG(platform.lstat(path).st_mode):
            return None
        with platform.read_quietly(path) as fd:
            text = read_up_to(fd, _MAX_POINTER_BYTES + 1)
        found = _POINTER.fullmatch(text)
        if found is None or len(text) > _MAX_POINTER_BYTES:
            if path.parent.parent == self.root:
                return None
            raise Doubt(f"{path} is a file that names no archive")
        bucket, name = found.groups()
        return self.root / bucket.decode() / name.decode()

    def _can_hold_pointers(self, directory: Path) -> bool:
        """Whether an entry of `directory`, which is below `root`, can be a pointer.

        Not below the `src` into which uv unpacks a source distribution. uv does so only in
        `sdists-v*`, and never above `sdists-v*/url/<h>/<revision>/src`. Any other `src` is the
        name of a package, whose pointers count.

        A `pyvenv.cfg` changes nothing: uv puts a venv only directly into `environments-v*` or
        into an archive, and `in_uv_cache` walks those apart.
        """
        parts = directory.relative_to(self.root).parts
        in_sdists = bool(parts) and _matches(parts[0], SDISTS)
        return not (in_sdists and "src" in parts[4:])

    def leads_away(self, link: Path) -> bool:
        """Whether the link may name an archive though `archive_of` gives None, by a name that
        cannot be compared. It opens nothing there, and neither may the caller."""
        return platform.leads_away(link, self._real_root)

    def outside(self, top: Path) -> Callable[[Path], None]:
        """The check to pass as `other` to a walk of `top` alone, when `top` holds a virtual
        environment, or several. Such links lead to many places, so not each one is a doubt.

        A link to a directory of this cache, or to its root, is a doubt, because it can reach an
        archive. So is a link that leads away, and one that reaches an archive through another
        link. A link to a directory outside the cache is no doubt, though it can lead back into
        the cache: a doubt would stop the cleaning for as long as the link is there. A dangling
        link is no doubt, and neither is a link to a file elsewhere, also when that is a file of an
        archive by a name that only `_is_in` would recognise. A link that loops raises an
        OSError (ELOOP), so every archive stays until the link goes.

        What is below `top` is read by its real path, so a link to it is no doubt, also when `top`
        is itself an archive.
        """
        real_top = Path(canonical(platform.realpath(top)))

        def check(link: Path) -> None:
            if self.leads_away(link):
                raise Doubt(f"{link} is a symlink that may lead to an archive by another name")
            try:
                real = platform.realpath(link, strict=True)
                mode = platform.lstat(real).st_mode
            except (FileNotFoundError, NotADirectoryError):
                return
            target = Path(canonical(real))
            if target == real_top or real_top in target.parents:
                return
            if (archive := self._archive_at(target)) is not None:
                raise Doubt(f"{link} is a symlink that reaches {archive} through another symlink")
            if stat.S_ISDIR(mode) and _is_in(Path(real), self._real_root):
                raise Doubt(f"{link} is a symlink to {target}, a directory of the cache")

        return check

    def walk(
        self,
        tops: Iterable[Path],
        *,
        into: dict[Path, list[Path]] | None = None,
        gone: Collection[Path] = (),
        other: Callable[[Path], None] | None = None,
        files: bool = False,
    ) -> dict[Path, list[Path]]:
        """Add to `into` each archive that a pointer below a top names, with its pointers. Return `into`.

        With `files`, pointer files count too, as `archive_of` reads them, and each top is below
        `root`. Then the walk does not enter an unpacked source distribution, whose symlinks are its
        own. Otherwise only symlinks count.
        The walk uses lstat and never enters a symlink. A top must be a real directory. A path in
        `gone`, with everything below it, is skipped: it went, or in a dry run would go, or the
        caller walks it apart. So is an entry that `is_own` names: no tool uses it again.
        A symlink from an archive into the same archive counts for nothing: uv writes
        `bin/python3 -> python` into each environment, which would then name itself for ever.
        A symlink that names no archive, and a file that should be a pointer and is none, go to
        `other`, which may raise `Doubt`, or ignore the path when the caller only collects
        archives. Without `other` it is a doubt. An OSError is raised as it is.
        """
        found = defaultdict(list) if into is None else into
        stack = list(tops)
        while stack:
            directory = stack.pop()
            if files and not self._can_hold_pointers(directory):
                continue
            with platform.scandir(directory) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
            for entry in entries:
                path = Path(entry.path)
                if path in gone or is_own(entry.name):
                    continue
                if entry.is_symlink():
                    if (archive := self.archive_of(path)) is not None:
                        if archive not in path.parents:
                            found.setdefault(archive, []).append(path)
                    elif other is None:
                        raise Doubt(f"{path} is a symlink that points outside the archives")
                    else:
                        other(path)
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif files:
                    try:
                        archive = self._named_in(path)
                    except Doubt:
                        if other is None:
                            raise
                        other(path)
                        continue
                    if archive is not None:
                        found.setdefault(archive, []).append(path)
        return found

    def in_uv_cache(
        self,
        cache: UvCache,
        *,
        into: dict[Path, list[Path]] | None = None,
        gone: Collection[Path] = (),
    ) -> dict[Path, list[Path]]:
        """Add to `into` each archive that something in the uv cache at `root` names. Return `into`.

        `cache` is what `list_uv_cache` gave for `root` with the same `gone`. The links of an
        environment to other places are no doubt, except as `outside` says. No file in it should be
        a pointer, but one directly in it counts if it is: a stray mark makes a group of pointers
        look like an environment. An environment that is an archive holds no pointer file. Raises
        the doubt of `cache`, and as `walk`, `is_environment` and `check_names` do.
        """
        if cache.doubt is not None:
            raise cache.doubt
        found = self.walk(cache.buckets, into=into, files=True, gone={*gone, *cache.environments})
        for environment in cache.environments:
            for path, archive in self._pointer_files_in(environment):
                found.setdefault(archive, []).append(path)
        archived = [archive for archive in cache.archives if is_environment(archive)]
        for environment in [*cache.environments, *archived]:
            self.walk([environment], into=found, other=self.outside(environment))
        self.check_names(found, cache.archives)
        return found

    def _pointer_files_in(self, environment: Path) -> Iterator[tuple[Path, Path]]:
        """Each valid pointer file directly in the environment, with its archive."""
        with platform.scandir(environment) as scan:
            paths = sorted(Path(entry.path) for entry in scan if not entry.is_symlink())
        for path in paths:
            if path.name in _ENVIRONMENT_MARKS:
                continue
            with suppress(Doubt):
                if (archive := self._named_in(path)) is not None:
                    yield path, archive

    def check_names(self, found: Iterable[Path], listed: Iterable[Path]) -> None:
        """Raise `Doubt` for a found archive that exists but is not in `listed`.

        A file system can find a target under another name than the directory has, so an archive
        that `listed` lacks might be in use. A dangling pointer is no doubt.
        """
        known = set(listed)
        for archive in found:
            if archive not in known and _exists(archive):
                raise Doubt(f"{archive} exists, but no archive directory has exactly that name")


def is_environment(directory: Path) -> bool:
    """Whether an entry of `environments-v*` or `archive-v*` is a virtual environment, finished or
    not. Not for another directory: the root of a uv cache holds a CACHEDIR.TAG too.

    Raises OSError when a mark cannot be looked up.
    """
    return any(_exists(directory / mark) for mark in _ENVIRONMENT_MARKS)


def _exists(path: Path) -> bool:
    """Whether anything stands at `path`. Raises OSError when that is not known."""
    try:
        platform.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _is_in(directory: Path, top: Path) -> bool:
    """Whether the directory is `top` or below it. Both are real paths.

    The file system says so, and not the spelling: a second mount gives `top` another path, and so
    does another letter case on Linux. Raises OSError when a directory above cannot be looked at.
    """
    wanted = platform.lstat(top)
    above = (directory, *directory.parents)
    return any(os.path.samestat(platform.lstat(each), wanted) for each in above)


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
