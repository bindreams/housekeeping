#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the cargo download cache with `cargo clean gc`, which cargo owns.

Config key: `executable` (the cargo binary). The cache is `${CARGO_HOME:-~/.cargo}`.

`cargo clean gc` is an unstable command. `RUSTC_BOOTSTRAP=1` lets a stable cargo run it.
It waits for the package-cache lock while a build holds it. The chore takes no lock itself,
and the runner's time limit bounds the wait.
"""

import os
import stat
from pathlib import Path

from housekeeping import log
from housekeeping.mode import dry_run
from housekeeping.reap import Context, finish
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import resolve_root

STATE = (".global-cache", ".package-cache", ".package-cache-mutate")


def main() -> None:
    ctx = Context.start("cargo")
    ctx.keys({"executable": str})
    if ctx.used is None:  # cargo deletes by itself, so the chore cannot keep single units
        finish(ctx)
    cargo_home = cargo_home_dir(ctx)
    if cargo_home is None or ctx.errors:
        finish(ctx)
    cargo_home = resolve_root(cargo_home)
    # A dry run of cargo creates its database and its lock files when they are missing. So a dry
    # run waits until a real run has made them. A real run needs none of them.
    paths = [(cargo_home, True)]
    if dry_run():
        paths += [(cargo_home / name, False) for name in STATE]
    if not all(exists(ctx, path, directory=directory) for path, directory in paths):
        finish(ctx)
    command = ["-Zgc", "clean", "gc", "--max-download-age=2days"]
    if dry_run():
        command.append("--dry-run")
    try:
        exe = tool("cargo", ctx.section().get("executable"))
        result = run_tool(exe, *command, env={**os.environ, "RUSTC_BOOTSTRAP": "1"})
    except (ToolNotFound, ToolFailed) as error:
        ctx.fail(f"cargo: {error}")
        finish(ctx)
    for line in filter(None, map(str.strip, result.stderr.splitlines())):
        log.info(f"cargo: {line}")
    finish(ctx)


def cargo_home_dir(ctx: Context) -> Path | None:
    """`$CARGO_HOME`, else `~/.cargo`. An empty variable counts as unset. None after an error."""
    value = os.environ.get("CARGO_HOME")
    if not value:
        return Path.home() / ".cargo"
    if not os.path.isabs(value):
        ctx.fail(f"cargo: CARGO_HOME must be an absolute path, not {value!r}.")
        return None
    return Path(value)


def exists(ctx: Context, path: Path, *, directory: bool) -> bool:
    """True if `path` exists as a directory or as a file. A missing path is logged, not an error."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        log.info(f"not present: {path}")
        return False
    except OSError as error:
        ctx.fail(f"{path}: {error}")
        return False
    if stat.S_ISDIR(mode) != directory:
        ctx.fail(f"{path} is not a {'directory' if directory else 'file'}")
        return False
    return True


if __name__ == "__main__":
    main()
