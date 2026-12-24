#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the prek cache. It never runs `prek`, because every prek command truncates `prek.log`,
the debug log of the last real run. It never touches the logs.

Config key: `root` (the cache directory). Default: `$PREK_HOME`, else `${XDG_CACHE_HOME:-~/.cache}/prek`,
or `%LOCALAPPDATA%\\prek` on Windows.
prek 0.5.12 and newer hold a shared flock on `<root>/.lock` while a command runs; older prek
holds it while it clones a repository.

prek runs uv with only `UV_CACHE_DIR` set (source v0.5.5 and v0.3.6), so a `UV_LINK_MODE` or a
`link-mode` in a `uv.toml` reaches it. prek makes a venv only below `<root>/hooks` (`uv venv` and
`uv pip install` on `hooks/<language>-<random>`), and in symlink mode that venv links into
`<root>/cache/uv/archive-v*`. The pointers in `cache/uv/wheels-v*`, `sdists-v*` and
`environments-v*` name archives in every link mode. While the archive of one is missing, uv fails
for a wheel from a local path, and offline for a wheel from an index. The chore keeps each archive
that a venv link or a pointer names. Which archives `cache/uv` names is one rule for this chore and
the uv chore: see `housekeeping.references`. The uv chore also counts a read of an archive as a use
of its pointer. This one does not.
"""

import fnmatch
import os
import stat
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

import platformdirs  # a dependency of housekeeping

from housekeeping import RESCUE, TRACKED, UNTRACKED, log, platform
from housekeeping.mode import dry_run
from housekeeping.platform import try_lock
from housekeeping.reap import Context, finish, reap
from housekeeping.references import Archives, Doubt, is_environment, unless_in_doubt
from housekeeping.units import Guard, at_depth, children, resolve_root

_BUCKETS = ("repos", "hooks", "scratch", "tools")
_POINTER_BUCKETS = ("wheels-v*", "sdists-v*", "environments-v*")


def main() -> None:
    ctx = Context.start("prek")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        root = default_root(ctx)
    if root is None:
        finish(ctx)
    root = resolve_root(root)
    guard = Guard(ctx)
    if not ctx.check_roots(root) or guard.real_dir(root) is None:
        finish(ctx)
    with try_lock(root / ".lock", create=not dry_run()) as free:
        if not free:
            log.info("kept: prek holds the cache lock")
            finish(ctx)
        clean(ctx, guard, root)
    finish(ctx)


def default_root(ctx: Context, platform: str = sys.platform) -> Path | None:
    """The cache directory as prek finds it. A relative `PREK_HOME` is an error, and so is a relative
    `LOCALAPPDATA`: prek takes it from its working directory, which the chore cannot know.

    prek expands a leading `~` in `PREK_HOME`, and ignores an `XDG_CACHE_HOME` that is not absolute.
    On Windows it never reads that variable, and an empty `LOCALAPPDATA` gives the known folder
    (`choose_base_strategy` of etcetera 0.11.0, in prek 0.4.14 and 0.6.2).
    """
    given = os.environ.get("PREK_HOME")
    if given:
        parts = Path(given).parts
        path = Path.home().joinpath(*parts[1:]) if parts[0] == "~" else Path(given)
        if not path.is_absolute():
            ctx.fail(f"prek: PREK_HOME must be an absolute path, not {given!r}.")
            return None
        return path
    if platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or platformdirs.user_data_dir())
        if not local.is_absolute():
            ctx.fail(f"prek: LOCALAPPDATA must be an absolute path, not {str(local)!r}.")
            return None
        return local / "prek"
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".cache"
    return base / "prek"


def clean(ctx: Context, guard: Guard, root: Path) -> None:
    errors = ctx.errors
    units = []
    for name in _BUCKETS:
        if directory := guard.real_dir(root, name):
            units += children(directory, errors=errors)
    cache = guard.real_dir(root, "cache")
    if cache:
        units += at_depth(cache, 2, skip={"uv", "_logs"}, errors=errors)
    gone = reap(ctx, units, idle=TRACKED)
    if cache and (uv := guard.real_dir(cache, "uv")):
        clean_uv(ctx, root, uv, set(gone))
    if directory := guard.real_dir(root, "patches"):
        reap(ctx, children(directory, errors=errors), age=RESCUE)


def clean_uv(ctx: Context, root: Path, uv: Path, gone: set) -> None:
    """Clean the uv cache of prek while uv does not hold its lock.

    The idle units go first, so the walk sees only the units that stay. `gone` holds the units
    that went or, in a dry run, would go.
    """
    errors = ctx.errors
    with try_lock(uv / ".lock", create=not dry_run()) as free:
        if not free:
            log.info("kept cache/uv: uv holds its cache lock")
            return
        gone |= set(reap(ctx, at_depth(uv, 2, skip={"archive-v*"}, errors=errors), idle=TRACKED))
        archives = cache(lambda: list_archives(ctx, uv))  # each directory is listed once
        refs = references(ctx, root, archives, gone)
        if refs is None:
            return
        reap(ctx, [archive for archive in archives() if archive not in refs], age=UNTRACKED)


def list_archives(ctx: Context, uv: Path) -> list[Path]:
    """The real directories in the real `archive-v*` buckets. A symlink is no bucket or archive."""
    buckets = [
        path
        for path in children(uv, dirs_only=True, errors=ctx.errors)
        if fnmatch.fnmatchcase(path.name, "archive-v*")
    ]
    return [
        archive
        for bucket in buckets
        for archive in children(bucket, dirs_only=True, errors=ctx.errors)
    ]


def references(
    ctx: Context, root: Path, archives: Callable[[], list[Path]], gone: set = frozenset()
) -> set[Path] | None:
    """The archives that a symlink below `<root>/hooks` or the uv cache of prek names. None if in
    doubt.

    `archives` lists the real archive directories. It is called only if the walk gets that far.
    The walk uses lstat and never enters a symlink. One message says why it is in doubt: a warning
    for a doubt, an error for a directory that it cannot read.
    """
    uv = root / "cache" / "uv"
    links = Archives(uv)

    def scan() -> set[Path]:
        found: dict[Path, list[Path]] = {}
        if (hooks := _real_hooks(root / "hooks")) is not None:
            links.walk([hooks], into=found, gone=gone, other=links.outside(hooks))
        buckets = _pointer_buckets(uv)
        environments = [
            entry
            for bucket in buckets
            if fnmatch.fnmatchcase(bucket.name, "environments-v*")
            for entry in children(bucket, errors=ctx.errors)
            if entry not in gone and not platform.is_link(entry) and is_environment(entry)
        ]
        links.in_uv_cache(buckets, environments, archives, into=found, gone=gone)
        return set(found)

    return unless_in_doubt(ctx, "prek", scan)


def _pointer_buckets(uv: Path) -> list[Path]:
    """The pointer buckets of `uv`. A symlink with such a name is a doubt. A file holds no pointer."""
    found = []
    with platform.scandir(uv) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    for entry in entries:
        if any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in _POINTER_BUCKETS):
            if entry.is_symlink():
                raise Doubt(f"{entry.path} is a symlink")
            if entry.is_dir(follow_symlinks=False):
                found.append(Path(entry.path))
    return found


def _real_hooks(hooks: Path) -> Path | None:
    """`hooks`, or None when there is no hook venv. A symlink is a doubt."""
    try:
        mode = platform.lstat(hooks).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    if stat.S_ISLNK(mode):
        raise Doubt(f"{hooks} is a symlink")
    return hooks if stat.S_ISDIR(mode) else None


if __name__ == "__main__":
    main()
