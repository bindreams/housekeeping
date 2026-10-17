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

import errno
import os
import re
import stat
from pathlib import Path

from housekeeping import TRACKED, config, log
from housekeeping.files import read_foreign
from housekeeping.reap import Context, finish, reap
from housekeeping.units import at_depth, children, resolve_root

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
    guard = Guard(ctx)
    # A bad root skips only itself: its error is reported, and the other roots are cleaned.
    bazel_root = resolve_root(bazel_root)
    deep = [resolve_root(jetbrains / tool) for tool in ("monorepo-tools", "analyzer")]
    flat = [resolve_root(jetbrains / tool) for tool in ("monorepo-bazelisk", "java-cmd", "Qodana")]
    units = []
    # The remembered checkouts are not inside the Bazel root, so a bad one stops only the discovery.
    discover = ctx.check_roots(bazel_root)
    for dirs in find_checkouts(guard, bazel_root if discover else None).values():
        units += checkout_units(guard, dirs)
    for root in deep:
        if ctx.check_roots(root):
            units += at_depth(root, 2, errors=ctx.errors)
    for root in flat:
        if ctx.check_roots(root):
            units += children(root, errors=ctx.errors)
    reap(ctx, units, idle=TRACKED)
    finish(ctx)


class Unreadable(Exception):
    """An lstat failed for a reason other than a missing path. The guard has reported it."""


class Guard:
    """Looks at paths by lstat. It reports each error and each symlink once per run."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.reported: set[Path] = set()

    def kind(self, path: Path, *, foreign: bool = False) -> int | None:
        """The st_mode of `path`. None if it is missing. Another OSError is an error, and raises.

        A `foreign` path comes from text that the chore does not own. If the OS cannot look it
        up (a name that is too long, a symlink loop), the text names no usable path, and the
        result is None with a debug line.
        """
        try:
            return os.lstat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            if foreign and error.errno in (errno.ENAMETOOLONG, errno.ELOOP):
                log.debug(f"{path}: {error.strerror}, so it names no usable workspace")
                return None
            if path not in self.reported:
                self.reported.add(path)
                self.ctx.fail(f"{path}: {error}")
            raise Unreadable from error

    def exists(self, path: Path, *, foreign: bool = False) -> bool:
        return self.kind(path, foreign=foreign) is not None

    def is_symlink(self, path: Path) -> bool:
        """True, with a warning, when `path` is a symlink. A symlink is never a real directory."""
        mode = self.kind(path)
        if mode is None or not stat.S_ISLNK(mode):
            return False
        if path not in self.reported:
            self.reported.add(path)
            log.warning(f"{path} is a symlink, so the chore skips it")
        return True

    def real_dir(self, path: Path) -> bool:
        """True for a real directory. A symlink is warned about and is never one."""
        if self.is_symlink(path):
            return False
        mode = self.kind(path)
        return mode is not None and stat.S_ISDIR(mode)


def out_dirs(guard: Guard, checkout: Path) -> tuple[dict[str, Path], bool]:
    """The real `out/dev-run` and `out/dev-data` of the checkout, and whether a part is unknown.

    A part is unknown when its lstat fails for a reason other than a missing path.
    """
    out = checkout / "out"
    found: dict[str, Path] = {}
    unknown = False
    try:
        if guard.is_symlink(out):
            return {}, False
    except Unreadable:
        return {}, True
    for name in _OUT_DIRS:
        try:
            if guard.real_dir(out / name):
                found[name] = out / name
        except Unreadable:
            unknown = True
    return found, unknown


def nearest_checkout(guard: Guard, workspace: Path) -> Path | None:
    """The first of the workspace and its parents with an `out/dev-run` or `out/dev-data`.

    A path with an unknown state ends the search: no checkout is named from a guess.
    """
    try:
        for candidate in (workspace, *workspace.parents):
            if any(guard.exists(candidate / "out" / name, foreign=True) for name in _OUT_DIRS):
                return candidate
    except Unreadable:
        pass
    return None


def workspace_of(base: Path) -> Path | None:
    """The workspace that `DO_NOT_BUILD_HERE` names. A relative or empty path is no workspace."""
    file = base / "DO_NOT_BUILD_HERE"
    text = read_foreign(file, _WORKSPACE_FILE_LIMIT)
    if text is None:
        return None
    text = text.strip()
    if not usable_path(text):
        log.debug(
            f"{file} holds {text!r}, which is no valid absolute path, so it names no workspace"
        )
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


def find_checkouts(guard: Guard, bazel_root: Path | None) -> dict[Path, dict[str, Path]]:
    """The live checkouts, by real path, each with its real `out/dev-run` and `out/dev-data`.

    The checkouts come from the remembered ones and, unless `bazel_root` is None, from its bases.
    """
    ctx = guard.ctx
    found: set[Path] = set()
    bases = [] if bazel_root is None else children(bazel_root, dirs_only=True, errors=ctx.errors)
    for base in bases:
        if not _BASE.fullmatch(base.name):
            continue
        workspace = workspace_of(base)
        checkout = None if workspace is None else nearest_checkout(guard, workspace)
        if workspace is not None and checkout is None:
            log.debug(f"{workspace} has no checkout with out/dev-run or out/dev-data above it")
        if checkout is not None:
            found.add(checkout)
    kept = {}
    remember = []
    for checkout in sorted({Path(os.path.realpath(path)) for path in found | set(remembered(ctx))}):
        dirs, unknown = out_dirs(guard, checkout)
        if dirs:
            kept[checkout] = dirs
        if dirs or unknown:  # a checkout of unknown state is not dropped
            remember.append(str(checkout))
        else:
            log.info(f"dropped checkout {checkout}: it has no real out/dev-run or out/dev-data")
    ctx.state.extras["checkouts"] = remember
    return kept


def checkout_units(guard: Guard, found: dict[str, Path]) -> list[Path]:
    ctx = guard.ctx
    units = []
    if "dev-run" in found:
        units += children(found["dev-run"], errors=ctx.errors)
    if "dev-data" in found:
        for product in children(found["dev-data"], errors=ctx.errors):
            system = product / "system"
            try:
                if guard.is_symlink(product) or guard.is_symlink(system):
                    continue
                if guard.real_dir(system):
                    units += children(system, skip=_KEPT_IN_SYSTEM, errors=ctx.errors)
            except Unreadable:
                continue
    return units


if __name__ == "__main__":
    main()
