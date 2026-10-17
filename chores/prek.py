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

Config key: `root` (the cache directory). Default: `$PREK_HOME`, else `${XDG_CACHE_HOME:-~/.cache}/prek`.
prek holds an flock on `<root>/.lock` while it clones a repository (tested).

prek runs uv with only `UV_CACHE_DIR` set (source v0.5.5 and v0.3.6), so a `UV_LINK_MODE` or a
`link-mode` in a `uv.toml` reaches it. prek makes a venv only below `<root>/hooks` (`uv venv` and
`uv pip install` on `hooks/<language>-<random>`), and in symlink mode that venv links into
`<root>/cache/uv/archive-v*`. The pointers in `cache/uv/wheels-v*`, `sdists-v*` and
`environments-v*` are symlinks to archives in every link mode, and uv fails on every command
while one dangles (tested). The chore keeps each archive that a venv link or a pointer names.
"""

import fnmatch
import os
import stat
from collections.abc import Callable
from functools import cache
from pathlib import Path

from housekeeping import RESCUE, TRACKED, UNTRACKED, log
from housekeeping.inuse import canonical
from housekeeping.locks import try_lock
from housekeeping.mode import dry_run
from housekeeping.reap import Context, finish, reap
from housekeeping.units import at_depth, children, resolve_root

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
    if not ctx.check_roots(root) or real_dir(ctx, root) is None:
        finish(ctx)
    with try_lock(root / ".lock", "flock", create=not dry_run()) as free:
        if not free:
            log.info("kept: prek holds the cache lock")
            finish(ctx)
        clean(ctx, root)
    finish(ctx)


def default_root(ctx: Context) -> Path | None:
    """The cache directory as prek finds it. A relative `PREK_HOME` is an error.

    prek expands a leading `~` in `PREK_HOME`, and ignores an `XDG_CACHE_HOME` that is not absolute.
    """
    given = os.environ.get("PREK_HOME")
    if given:
        parts = Path(given).parts
        path = Path.home().joinpath(*parts[1:]) if parts[0] == "~" else Path(given)
        if not path.is_absolute():
            ctx.fail(f"prek: PREK_HOME must be an absolute path, not {given!r}.")
            return None
        return path
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return base / "prek"


def clean(ctx: Context, root: Path) -> None:
    errors = ctx.errors
    units = []
    for name in _BUCKETS:
        if directory := real_dir(ctx, root, name):
            units += children(directory, errors=errors)
    cache = real_dir(ctx, root, "cache")
    if cache:
        units += at_depth(cache, 2, skip={"uv", "_logs"}, errors=errors)
    gone = reap(ctx, units, idle=TRACKED)
    if cache and (uv := real_dir(ctx, cache, "uv")):
        clean_uv(ctx, root, uv, set(gone))
    if directory := real_dir(ctx, root, "patches"):
        reap(ctx, children(directory, errors=errors), age=RESCUE)


def clean_uv(ctx: Context, root: Path, uv: Path, gone: set) -> None:
    """Clean the uv cache of prek while uv does not hold its lock.

    The idle units go first, so the walk sees only the units that stay. `gone` holds the units
    that went or, in a dry run, would go.
    """
    errors = ctx.errors
    with try_lock(uv / ".lock", "flock", create=not dry_run()) as free:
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


class _Doubt(Exception):
    """The walk cannot be sure that it saw every reference."""


def references(
    ctx: Context, root: Path, archives: Callable[[], list[Path]], gone: set = frozenset()
) -> set[Path] | None:
    """The archives that a symlink below `<root>/hooks` or a uv pointer names. None if in doubt.

    `archives` lists the real archive directories. It is called only if the walk gets that far.
    The walk uses lstat and never enters a symlink. One warning says why it is in doubt.
    """
    uv = root / "cache" / "uv"
    try:
        found = _walk_hooks(root / "hooks", uv, gone)
        for bucket in _pointer_buckets(uv):
            found |= _walk(bucket, uv, gone, strict=True)
        listed = set(archives())
        for archive in found - listed:  # a file system can find a link target under another name
            if os.path.lexists(archive):
                raise _Doubt(f"{archive} exists, but no archive directory has exactly that name")
    except _Doubt as doubt:
        log.warning(f"prek: the archive references are unknown, so no archive goes: {doubt}")
        return None
    except OSError as error:
        log.warning(f"prek: the archive references are unknown, so no archive goes: {error}")
        return None
    return found


def _pointer_buckets(uv: Path) -> list[Path]:
    """The pointer buckets of `uv`. A bucket that is no real directory is a doubt."""
    found = []
    with os.scandir(uv) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    for entry in entries:
        if any(fnmatch.fnmatchcase(entry.name, pattern) for pattern in _POINTER_BUCKETS):
            if not entry.is_dir(follow_symlinks=False):
                raise _Doubt(f"{entry.path} is not a directory")
            found.append(Path(entry.path))
    return found


def _walk_hooks(hooks: Path, uv: Path, gone: set) -> set[Path]:
    try:
        mode = os.lstat(hooks).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return set()  # no hook venv
    if stat.S_ISLNK(mode):
        raise _Doubt(f"{hooks} is a symlink")
    return _walk(hooks, uv, gone, strict=False) if stat.S_ISDIR(mode) else set()


def _walk(top: Path, uv: Path, gone: set, *, strict: bool) -> set[Path]:
    """The archives that the symlinks below `top` name.

    A symlink to a directory that the walk does not read is a doubt. In a `strict` tree, which
    holds only uv pointers, any symlink that names no archive is a doubt too.
    """
    found: set[Path] = set()
    real_top = Path(canonical(os.path.realpath(top)))
    real_uv = canonical(os.path.realpath(uv))
    stack = [top]
    while stack:
        with os.scandir(stack.pop()) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        for entry in entries:
            path = Path(entry.path)
            kind = entry.stat(follow_symlinks=False).st_mode
            if path in gone:
                continue
            if stat.S_ISDIR(kind):
                stack.append(path)
            elif stat.S_ISLNK(kind):
                archive = _archive_of(path, uv, real_uv)
                if archive is not None:
                    found.add(archive)
                elif strict:
                    raise _Doubt(f"{path} is a symlink that points outside the archives")
                elif _is_foreign_directory(path, real_top):
                    raise _Doubt(f"{path} is a symlink to a directory outside the hook venvs")
    return found


def _archive_of(link: Path, uv: Path, real_uv: str) -> Path | None:
    """The archive that the symlink points into. The link itself is never followed.

    The directory part of the target resolves by real paths, as the kernel does it. The target
    and `real_uv` get the on-disk spelling, so a `root` in another case still matches.
    """
    full = os.path.join(link.parent, os.readlink(link).rstrip("/") or "/")
    directory, name = os.path.split(full)
    if name in (".", ".."):
        resolved = Path(canonical(os.path.realpath(full)))
    else:
        resolved = Path(canonical(os.path.join(os.path.realpath(directory), name)))
    try:
        parts = resolved.relative_to(real_uv).parts
    except ValueError:
        return None
    if len(parts) < 2 or not fnmatch.fnmatchcase(parts[0], "archive-v*"):
        return None
    return uv / parts[0] / parts[1]


def _is_foreign_directory(link: Path, real_top: Path) -> bool:
    """True for a link to a directory that the walk does not read. A dangling link is no doubt.

    A directory below `hooks` is read through its real path, so a link to it is no doubt.
    """
    try:
        if not stat.S_ISDIR(os.stat(link).st_mode):
            return False
    except (FileNotFoundError, NotADirectoryError):
        return False
    target = Path(canonical(os.path.realpath(link)))
    return target != real_top and real_top not in target.parents


def real_dir(ctx: Context, base: Path, *names: str) -> Path | None:
    """The path below `base` if `base` and each part below it are real directories.

    A symlink is warned about. A missing path gives None without a warning.
    """
    for path in (base, *(base.joinpath(*names[: i + 1]) for i in range(len(names)))):
        try:
            mode = os.lstat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            ctx.fail(f"{path}: {error}")
            return None
        if stat.S_ISLNK(mode):
            log.warning(f"{path} is a symlink, so the chore skips it")
            return None
        if not stat.S_ISDIR(mode):
            return None
    return path


if __name__ == "__main__":
    main()
