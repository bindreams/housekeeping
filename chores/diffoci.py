#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the diffoci local cache. All entries of the root are one unit. The root stays.

The root is a containerd content store with a metadata database: `blobs/`, `labels/`, `ingest/`
and `diffoci.db`. The database names the blobs, so no entry is safe alone. The root directory
stays, because diffoci makes it with `MkdirAll`, which fails on a symlink that dangles.

Config key: `root`. Default: `$DIFFOCI_LOCAL_CACHE`, else `<user cache>/diffoci` for a user and
`/var/cache/diffoci` for root. This is `defaultLocalCache` in diffoci v0.1.8
(`cmd/diffoci/backend/localbackend/localbackend.go`), where `envutil.String` takes the variable
as it is, empty or not. `<user cache>` is Go's `os.UserCacheDir`: `~/Library/Caches` on macOS,
and on Linux `$XDG_CACHE_HOME`, else `~/.cache`. When `os.UserCacheDir` fails, which a relative
`XDG_CACHE_HOME` on Linux causes, diffoci uses `/var/cache/diffoci`, and so does the chore.
"""

import os
import stat
import sys
from pathlib import Path

from housekeeping import TRACKED, log
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Group, children, resolve_root


def main() -> None:
    ctx = Context.start("diffoci")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        try:
            root = default_root()
        except ValueError as error:
            ctx.fail(f"diffoci: {error}")
            finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    listing_errors: list[str] = []
    entries = children(root, errors=listing_errors) if real_dir(ctx, root) else []
    ctx.errors.extend(listing_errors)
    if listing_errors:  # a group without the entry that failed would split the store
        log.warning(f"{root}: an entry cannot be read, so the chore keeps the whole store")
        entries = []
    reap(ctx, [Group(tuple(entries))] if entries else [], idle=TRACKED)
    finish(ctx)


def default_root(platform: str = sys.platform, euid: int | None = None) -> Path:
    """The local cache of diffoci. A relative `DIFFOCI_LOCAL_CACHE` is a ValueError."""
    given = os.environ.get("DIFFOCI_LOCAL_CACHE")
    if given is not None:
        if not os.path.isabs(given):
            raise ValueError(f"DIFFOCI_LOCAL_CACHE must be an absolute path, not {given!r}.")
        return Path(given)
    if (os.geteuid() if euid is None else euid) != 0:
        base = user_cache_dir(platform)
        if base is not None:
            return base / "diffoci"
    return Path("/var/cache/diffoci")


def user_cache_dir(platform: str) -> Path | None:
    """Go's `os.UserCacheDir` for macOS and Linux. None where Go gives an error."""
    if platform == "darwin":
        return Path.home() / "Library" / "Caches"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if not xdg:
        return Path.home() / ".cache"
    return Path(xdg) if os.path.isabs(xdg) else None


def real_dir(ctx: Context, path: Path) -> bool:
    """True if `path` is a real directory. A symlink is warned about. A missing path gives False."""
    try:
        mode = os.lstat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        ctx.fail(f"{path}: {error}")
        return False
    if stat.S_ISLNK(mode):
        log.warning(f"{path} is a symlink, so the chore skips it")
        return False
    return stat.S_ISDIR(mode)


if __name__ == "__main__":
    main()
