#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the npm cache (`_cacache`). It never runs `npm cache verify`.

Config keys: `root` (the `_cacache` directory, default `<npm config get cache>/_cacache`) and
`executable` (the npm binary, used only when `root` is not set).

cacache keeps content that exists already, so a fresh index entry can point to content that
the chore deleted. The next npm command that uses it can fail once with ENOENT. The one after
it fetches the data again and works.
The chore never reads the index, because a read would refresh its atime every night.
"""

import os
import tempfile
from pathlib import Path

from housekeeping import TRACKED
from housekeeping.reap import Context, finish, reap
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import Guard, Unit, at_depth, children, resolve_root


def main() -> None:
    ctx = Context.start("npm")
    ctx.keys({"root": str, "executable": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        try:
            cache = cache_dir(tool("npm", ctx.section().get("executable")))
        except (ToolNotFound, ToolFailed, ValueError) as error:
            ctx.fail(f"npm: {error}")
            finish(ctx)
        cache = resolve_root(cache)
        if not ctx.check_roots(cache):
            finish(ctx)
        root = cache / "_cacache"
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    reap(ctx, cache_units(Guard(ctx), root), idle=TRACKED, log_units=False)
    finish(ctx)


def cache_dir(exe: Path) -> Path:
    """The npm cache directory, which holds `_cacache`.

    Every npm command writes a debug log and deletes the oldest ones beyond 10. The logs of
    this command go to a private directory, so the user's logs stay as they are. Every npm
    command also starts the update notifier, which writes a stamp file beside the cache and
    uses the network, so it is turned off here.

    npm gets both settings from its environment: on Windows it is a batch file, and cmd.exe would
    parse a path on its command line, where a `&` ends the command.
    """
    with tempfile.TemporaryDirectory(prefix="housekeeping-npm-") as logs:
        settings = {"npm_config_logs_dir": logs, "npm_config_update_notifier": "false"}
        # npm takes the names in any case.
        env = {name: value for name, value in os.environ.items() if name.lower() not in settings}
        result = run_tool(exe, "config", "get", "cache", env=env | settings)
    cache = result.stdout.strip()
    if not Path(cache).is_absolute():
        raise ValueError(f"npm gave no absolute cache path: {cache!r}")
    return Path(cache)


def cache_units(guard: Guard, root: Path) -> list[Unit]:
    """The content files, the index files and the `tmp` entries of a real `_cacache` directory."""
    errors = guard.ctx.errors
    units: list[Unit] = []
    if guard.real_dir(root) is None:
        return units
    if directory := guard.real_dir(root, "content-v2"):
        units += at_depth(directory, 4, errors=errors)
    if directory := guard.real_dir(root, "index-v5"):
        units += at_depth(directory, 3, errors=errors)
    if directory := guard.real_dir(root, "tmp"):
        units += children(directory, errors=errors)
    return units


if __name__ == "__main__":
    main()
