#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the Homebrew download cache `<brew --cache>/downloads`.

Config key: `executable` (the brew binary).

The chore never runs `brew cleanup`, which also removes old installed versions. It never
touches anything outside `<brew --cache>/downloads`. Homebrew does not record the use of a
download, so a download goes 14 days after it was made. Homebrew downloads with
`curl --remote-time`, so the mtime can be the time of the server. The ctime is the time of
the download, so the age is the newer of the two, as in Homebrew itself.
"""

import os
import stat
from pathlib import Path

from housekeeping import UNTRACKED, log
from housekeeping.reap import Context, finish, reap
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import Unit, children, resolve_root


def main() -> None:
    ctx = Context.start("brew")
    ctx.keys({"executable": str})
    if ctx.errors:
        finish(ctx)
    try:
        cache = cache_dir(tool("brew", ctx.section().get("executable")))
    except (ToolNotFound, ToolFailed, ValueError) as error:
        ctx.fail(f"brew: {error}")
        finish(ctx)
    cache = resolve_root(cache)
    if not ctx.check_roots(cache):
        finish(ctx)
    units: list[Unit] = []
    if downloads := real_dir(ctx, cache, "downloads"):
        units = children(downloads, errors=ctx.errors)
    reap(ctx, units, age=UNTRACKED, evidence=made_at)
    finish(ctx)


def cache_dir(exe: Path) -> Path:
    """The Homebrew cache. brew reads `HOMEBREW_CACHE` itself, so the environment goes through."""
    cache = run_tool(exe, "--cache").stdout.strip()
    if not cache or not os.path.isabs(cache):
        raise ValueError(f"brew gave no absolute cache path: {cache!r}")
    return Path(cache)


def made_at(unit: Unit) -> float:
    info = os.lstat(unit)
    return max(info.st_mtime, info.st_ctime)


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
