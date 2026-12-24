#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the IntelliSense cache of the VS Code C/C++ extension.

The units are the entries of the root, except `ipch`, and the entries of `ipch`. Each per-hash
directory of the root holds the browse database (`.browse.VC.db`) of one workspace. Each
`ipch/<hash>` holds the precompiled headers of one workspace. The extension builds them again
when it needs them. `ipch` itself is no unit: one active workspace must not keep the stale
precompiled headers of the others.

Config key: `root`. Default: `<user cache>/vscode-cpptools`. This is `getCacheStoragePath` in
vscode-cpptools v1.36.0 (`Extension/src/common.ts`): `~/Library/Caches` on macOS, and on Linux a
non-empty `$XDG_CACHE_HOME` (even a relative one, which is an error here), else `~/.cache`. On
Windows it is `%LOCALAPPDATA%\\Microsoft`. Without that variable the extension names no place, and
what its language server then uses is not known, so that is an error here.
The extension has no environment variable for this path. Its setting `C_Cpp.intelliSenseCachePath`
is in the VS Code settings, which the chore does not read, so set `root` for that setting.
"""

import os
import sys
from pathlib import Path

from housekeeping import TRACKED
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Guard, Unit, children, resolve_root


def main() -> None:
    ctx = Context.start("vscode-cpptools")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        try:
            root = default_root()
        except ValueError as error:
            ctx.fail(f"vscode-cpptools: {error}")
            finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    reap(ctx, cache_units(Guard(ctx), root), idle=TRACKED)
    finish(ctx)


def default_root(platform: str = sys.platform) -> Path:
    """The cache directory of the extension. A ValueError names the variable that gives none."""
    if platform == "darwin":
        return Path.home() / "Library" / "Caches" / "vscode-cpptools"
    if platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if not local or not Path(local).is_absolute():
            raise ValueError(f"LOCALAPPDATA must be an absolute path, not {local!r}.")
        return Path(local) / "Microsoft" / "vscode-cpptools"
    if xdg := os.environ.get("XDG_CACHE_HOME"):
        if not Path(xdg).is_absolute():
            raise ValueError(f"XDG_CACHE_HOME must be an absolute path, not {xdg!r}.")
        return Path(xdg) / "vscode-cpptools"
    return Path.home() / ".cache" / "vscode-cpptools"


def cache_units(guard: Guard, root: Path) -> list[Unit]:
    """The entries of the resolved root except `ipch`, and the entries of `ipch`."""
    errors = guard.ctx.errors
    if not guard.real_dir(root):
        return []
    units: list[Unit] = children(root, skip={"ipch"}, errors=errors)
    if guard.real_dir(root, "ipch"):
        units += children(root / "ipch", errors=errors)
    return units


if __name__ == "__main__":
    main()
