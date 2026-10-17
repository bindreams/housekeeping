#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the Hugging Face cache: the model, dataset and space caches in `hub`, and `xet`.

Config key: `root` (HF_HOME). With `root`, the hub is `root/hub` and the xet cache is `root/xet`,
and no variable counts. Without it, the chore finds each directory as huggingface_hub 2.2.0 does
(`src/huggingface_hub/constants.py`, tag v2.2.0):
- HF_HOME: `$HF_HOME`, else `${XDG_CACHE_HOME:-~/.cache}/huggingface`. `~` and `$VAR` are expanded in
  the whole value. There is no platform default, so macOS also uses `~/.cache`.
- The hub: `$HF_HUB_CACHE`, else `$HUGGINGFACE_HUB_CACHE`, else `HF_HOME/hub`. `~` and `$VAR` are
  expanded in the value.
- The xet cache: `$HF_XET_CACHE` as it is (no expansion), else `HF_HOME/xet`.
An empty or relative path is an error: huggingface_hub would use the working directory.

The chore never touches `xet/logs` or anything else in HF_HOME, such as `token`, `assets` and
`stored_tokens`.
"""

import fnmatch
import os
import stat
from collections.abc import Callable
from pathlib import Path

from housekeeping import TRACKED, log
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Unit, children, resolve_root

_HUB_KINDS = ("models--*", "datasets--*", "spaces--*")


def main() -> None:
    ctx = Context.start("huggingface")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    try:
        hub, xet = cache_dirs(root, ctx.check_roots)
    except ValueError as error:
        ctx.fail(f"huggingface: {error}")
        finish(ctx)
    # A bad root skips only itself: its error is reported, and the other root is cleaned.
    hub = hub if hub is not None and ctx.check_roots(hub) else None
    xet = xet if xet is not None and ctx.check_roots(xet) else None
    reap(ctx, cache_units(ctx, hub, xet), idle=TRACKED)
    finish(ctx)


def default_root() -> Path:
    """HF_HOME as huggingface_hub computes it. A relative result is a ValueError."""
    fallback = os.path.join(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"), "huggingface")
    value = os.path.expandvars(os.path.expanduser(os.environ.get("HF_HOME", fallback)))
    if not os.path.isabs(value):
        raise ValueError(f"the root {value!r} must be an absolute path.")
    return Path(value)


def cache_dirs(
    root: Path | None, home_ok: Callable[[Path], bool] = lambda home: True
) -> tuple[Path | None, Path | None]:
    """The hub and the xet cache, each resolved as a root of its own.

    A directory below HF_HOME is resolved after HF_HOME. HF_HOME is not read when both are set apart.
    `home_ok` gets the resolved HF_HOME once, when a directory is below it. If it says False,
    each directory below HF_HOME is None. A ValueError names a relative path.
    """
    home: Path | None = None
    home_good = True

    def below_home(name: str) -> Path | None:
        nonlocal home, home_good
        if home is None:
            home = resolve_root(root if root is not None else default_root())
            home_good = home_ok(home)
        return resolve_root(home / name) if home_good else None

    hub_name = next((n for n in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE") if n in os.environ), None)
    if root is None and hub_name is not None:
        hub = resolve_root(
            absolute(hub_name, os.path.expandvars(os.path.expanduser(os.environ[hub_name])))
        )
    else:
        hub = below_home("hub")
    if root is None and "HF_XET_CACHE" in os.environ:
        xet = resolve_root(absolute("HF_XET_CACHE", os.environ["HF_XET_CACHE"]))
    else:
        xet = below_home("xet")
    return hub, xet


def absolute(name: str, value: str) -> Path:
    if not os.path.isabs(value):
        raise ValueError(f"{name} must be an absolute path, not {value!r}.")
    return Path(value)


def cache_units(ctx: Context, hub: Path | None, xet: Path | None) -> list[Unit]:
    """The kind directories of the hub and the entries of the xet cache, except `logs`.

    A directory that is None is skipped.
    """
    errors = ctx.errors
    units: list[Unit] = []
    checked: dict[Path, bool] = {}

    def real(path: Path) -> bool:  # `checked` keeps one warning per path
        if path not in checked:
            checked[path] = real_dir(ctx, path)
        return checked[path]

    if hub is not None and real(hub):
        units += [
            path
            for path in children(hub, errors=errors)
            if any(fnmatch.fnmatchcase(path.name, kind) for kind in _HUB_KINDS)
        ]
    if xet is not None and real(xet):
        units += children(xet, skip={"logs"}, errors=errors)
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
