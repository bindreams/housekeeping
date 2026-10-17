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
vscode-cpptools v1.34.4 (`Extension/src/common.ts`): `~/Library/Caches` on macOS, and on Linux a
non-empty `$XDG_CACHE_HOME` (even a relative one, which is an error here), else `~/.cache`.
The extension has no environment variable for this path. Its setting `C_Cpp.intelliSenseCachePath`
is in the VS Code settings, which the chore does not read, so set `root` for that setting.
"""

import os
import stat
import sys
from pathlib import Path

from housekeeping import TRACKED, log
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Unit, children, resolve_root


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
    reap(ctx, cache_units(ctx, root), idle=TRACKED)
    finish(ctx)


def default_root(platform: str = sys.platform) -> Path:
    """The cache directory of the extension. A relative `XDG_CACHE_HOME` is a ValueError."""
    if platform == "darwin":
        return Path.home() / "Library" / "Caches" / "vscode-cpptools"
    if xdg := os.environ.get("XDG_CACHE_HOME"):
        if not os.path.isabs(xdg):
            raise ValueError(f"XDG_CACHE_HOME must be an absolute path, not {xdg!r}.")
        return Path(xdg) / "vscode-cpptools"
    return Path.home() / ".cache" / "vscode-cpptools"


def cache_units(ctx: Context, root: Path) -> list[Unit]:
    """The entries of the resolved root except `ipch`, and the entries of `ipch`."""
    errors = ctx.errors
    if not real_dir(ctx, root):
        return []
    units: list[Unit] = children(root, skip={"ipch"}, errors=errors)
    if real_dir(ctx, root / "ipch"):
        units += children(root / "ipch", errors=errors)
    return units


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
