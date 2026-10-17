#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the cargo-xwin cache: each entry of the root is one unit.

The root holds `xwin/` (the MSVC CRT and the Windows SDK, with the `DONE` marker inside),
`windows-msvc-sysroot/`, `cmake/` and the tool symlinks `clang-cl`, `lld-link`, `llvm-lib` and
`llvm-dlltool`. cargo-xwin makes the symlinks again at each run. The chore removes a symlink as a
link and never follows it. cargo-xwin downloads a missing `xwin` or sysroot again.

Config key: `root`. Default: `$XWIN_CACHE_DIR`, else `<user cache>/cargo-xwin`. This is
`prepare_cache_dir` and `get_default_cache_dir` in cargo-xwin v0.23.1 (`src/cache.rs`, with
`XWIN_CACHE_DIR` in `src/options.rs`), which parses the variable with clap 4.6 and takes an empty
value as it is. `<user cache>` is `dirs::cache_dir()` of dirs 6.0.0 (dirs-dev/dirs-rs, commit
00511bd): `~/Library/Caches` on macOS, and on Linux an absolute `$XDG_CACHE_HOME`, else `~/.cache`.
"""

import os
import stat
import sys
from pathlib import Path

from housekeeping import TRACKED, log
from housekeeping.reap import Context, finish, reap
from housekeeping.units import children, resolve_root


def main() -> None:
    ctx = Context.start("cargo-xwin")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        try:
            root = default_root()
        except ValueError as error:
            ctx.fail(f"cargo-xwin: {error}")
            finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    units = children(root, errors=ctx.errors) if real_dir(ctx, root) else []
    reap(ctx, units, idle=TRACKED)
    finish(ctx)


def default_root(platform: str = sys.platform) -> Path:
    """The cache directory of cargo-xwin. A relative `XWIN_CACHE_DIR` is a ValueError."""
    given = os.environ.get("XWIN_CACHE_DIR")
    if given is not None:
        if not os.path.isabs(given):
            raise ValueError(f"XWIN_CACHE_DIR must be an absolute path, not {given!r}.")
        return Path(given)
    if platform == "darwin":
        return Path.home() / "Library" / "Caches" / "cargo-xwin"
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return base / "cargo-xwin"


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
