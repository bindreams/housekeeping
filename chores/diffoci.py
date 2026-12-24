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
`XDG_CACHE_HOME` on Linux causes, diffoci uses `/var/cache/diffoci`, and so does the chore. On
Windows it is `%LOCALAPPDATA%`. A relative value, and `/var/cache/diffoci` for an empty one,
would depend on the working directory of diffoci, so both are errors here.
"""

import os
import sys
from pathlib import Path

from housekeeping import TRACKED, log
from housekeeping.errors import Errors
from housekeeping.golang import user_cache_dir
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Group, Guard, children, resolve_root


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
    listing_errors = Errors()  # local: it keeps a failure that the run reported before
    entries = children(root, errors=listing_errors) if Guard(ctx).real_dir(root) else []
    ctx.errors.extend(listing_errors)
    if listing_errors:  # a group without the entry that failed would split the store
        log.warning(f"{root}: an entry cannot be read, so the chore keeps the whole store")
        entries = []
    # Members go back last first, and one that cannot go back ends that. So the database comes
    # first: it never returns to a store whose blobs are gone.
    entries.sort(key=lambda path: path.name != "diffoci.db")
    reap(ctx, [Group(tuple(entries))] if entries else [], idle=TRACKED)
    finish(ctx)


def default_root(platform: str = sys.platform, euid: int | None = None) -> Path:
    """The local cache of diffoci. A ValueError names the variable that gives no place."""
    given = os.environ.get("DIFFOCI_LOCAL_CACHE")
    if given is not None:
        if not Path(given).is_absolute():
            raise ValueError(f"DIFFOCI_LOCAL_CACHE must be an absolute path, not {given!r}.")
        return Path(given)
    if platform == "win32":  # no user is root there, and Go's Geteuid gives -1
        return user_cache_dir(platform) / "diffoci"
    if (os.geteuid() if euid is None else euid) != 0:
        try:
            return user_cache_dir(platform) / "diffoci"
        except ValueError:  # Go failed: diffoci warns and uses the system path
            pass
    return Path("/var/cache/diffoci")


if __name__ == "__main__":
    main()
