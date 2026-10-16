#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the dev-run and dev-data caches of JetBrains monorepo checkouts, and the JetBrains tool caches.

Config key: `bazel-root` (default `<cache>/JetBrains/MonorepoBazel`). The chore reads it only to
find the checkouts. It never touches `out/dev-data/*/config`, or the Bazel caches themselves.
"""

import os
import re
import stat
from pathlib import Path

from housekeeping import TRACKED, config, log
from housekeeping.files import read_foreign
from housekeeping.reap import Context, finish, reap
from housekeeping.units import at_depth, children

_BASE = re.compile(r"[0-9a-f]{32}")
_KEPT_IN_SYSTEM = {"LocalHistory", "fileHistory", "plugins", "log"}
_OUT_DIRS = ("dev-run", "dev-data")
_WORKSPACE_FILE_LIMIT = 1024 * 1024  # DO_NOT_BUILD_HERE holds one path


def main() -> None:
    ctx = Context.start("jetbrains-monorepo")
    ctx.keys({"bazel-root": str})
    jetbrains = config.cache_dir() / "JetBrains"
    bazel_root = ctx.path("bazel-root", jetbrains / "MonorepoBazel")
    if ctx.errors:
        finish(ctx)
    units = []
    for dirs in find_checkouts(ctx, bazel_root).values():
        units += checkout_units(ctx, dirs)
    for tool in ("monorepo-tools", "analyzer"):
        units += at_depth(jetbrains / tool, 2, errors=ctx.errors)
    for tool in ("monorepo-bazelisk", "java-cmd", "Qodana"):
        units += children(jetbrains / tool, errors=ctx.errors)
    reap(ctx, units, idle=TRACKED)
    finish(ctx)


def real_dir(path: Path) -> bool:
    """True for a real directory. A symlink is never one, even when it points to a directory."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def out_dirs(checkout: Path) -> dict[str, Path]:
    """The real `out/dev-run` and `out/dev-data` of the checkout. A symlink is warned about."""
    out = checkout / "out"
    if os.path.islink(out):
        log.warning(f"{out} is a symlink, so the chore skips it")
        return {}
    found = {}
    for name in _OUT_DIRS:
        path = out / name
        if real_dir(path):
            found[name] = path
        elif os.path.islink(path):
            log.warning(f"{path} is a symlink, so the chore skips it")
    return found


def nearest_checkout(workspace: Path) -> Path | None:
    for candidate in (workspace, *workspace.parents):
        if any(os.path.lexists(candidate / "out" / name) for name in _OUT_DIRS):
            return candidate
    return None


def workspace_of(base: Path) -> Path | None:
    """The workspace that `DO_NOT_BUILD_HERE` names. A relative or empty path is no workspace."""
    file = base / "DO_NOT_BUILD_HERE"
    text = read_foreign(file, _WORKSPACE_FILE_LIMIT)
    if text is None:
        return None
    text = text.strip()
    if not os.path.isabs(text):
        log.debug(f"{file} holds {text!r}, which is no absolute path, so it names no workspace")
        return None
    return Path(text)


def remembered(ctx: Context) -> list[Path]:
    saved = ctx.state.extras.get("checkouts", [])
    if not isinstance(saved, list) or not all(isinstance(item, str) for item in saved):
        log.warning("the remembered checkouts have an invalid shape, so they are forgotten")
        return []
    paths = []
    for item in saved:
        if usable_path(item):
            paths.append(Path(item))
        else:
            log.warning(f"dropped checkout {item!r}: it is no valid absolute path")
    return paths


def usable_path(text: str) -> bool:
    """True for an absolute path that the OS can look up. A NUL or a lone surrogate makes it raise."""
    try:
        os.fsencode(text)
    except UnicodeEncodeError:
        return False
    return os.path.isabs(text) and "\0" not in text


def find_checkouts(ctx: Context, bazel_root: Path) -> dict[Path, dict[str, Path]]:
    """The live checkouts, by real path, each with its real `out/dev-run` and `out/dev-data`."""
    found: set[Path] = set()
    for base in children(bazel_root, dirs_only=True, errors=ctx.errors):
        if not _BASE.fullmatch(base.name):
            continue
        workspace = workspace_of(base)
        checkout = None if workspace is None else nearest_checkout(workspace)
        if workspace is not None and checkout is None:
            log.debug(f"{workspace} has no checkout with out/dev-run or out/dev-data above it")
        if checkout is not None:
            found.add(checkout)
    kept = {}
    for checkout in sorted({Path(os.path.realpath(path)) for path in found | set(remembered(ctx))}):
        dirs = out_dirs(checkout)
        if dirs:
            kept[checkout] = dirs
        else:
            log.info(f"dropped checkout {checkout}: it has no real out/dev-run or out/dev-data")
    ctx.state.extras["checkouts"] = [str(checkout) for checkout in kept]
    return kept


def checkout_units(ctx: Context, found: dict[str, Path]) -> list[Path]:
    units = []
    if "dev-run" in found:
        units += children(found["dev-run"], errors=ctx.errors)
    if "dev-data" in found:
        for product in children(found["dev-data"], errors=ctx.errors):
            system = product / "system"
            if skip_symlink(product) or skip_symlink(system):
                continue
            if real_dir(system):
                units += children(system, skip=_KEPT_IN_SYSTEM, errors=ctx.errors)
    return units


def skip_symlink(path: Path) -> bool:
    """True, with a warning, when `path` is a symlink. Each path is met once per run."""
    if not os.path.islink(path):
        return False
    log.warning(f"{path} is a symlink, so the chore skips it")
    return True


if __name__ == "__main__":
    main()
