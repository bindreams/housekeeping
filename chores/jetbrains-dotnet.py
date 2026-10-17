#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the .NET caches of the JetBrains tools: ReSharper, Rider and `dotnet` helpers.

The chore never touches `Local/{Shared,InspectCode,ReSharper,Tests}` or the IDE directories
in `~/Library/Application Support/JetBrains`.
"""

import stat
import sys
from pathlib import Path

from housekeeping import TRACKED
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Group, Guard, Unit, at_depth, children, resolve_root

_MARKER = ".LocalPackageMeta.v1.sexp"
_FINE = ("NugetLocalRestore", "SolutionCaches")  # named in a Transient version directory


def main() -> None:
    ctx = Context.start("jetbrains-dotnet")
    ctx.keys({})
    guard = Guard(ctx)
    home = Path.home()
    trees = [(home / ".local" / "share" / "JetBrains", (), True)]
    if sys.platform == "darwin":
        trees.append((home / "Library" / "Application Support" / "JetBrains", ("Local",), False))
    trees = [(resolve_root(path), local, tools) for path, local, tools in trees]
    trees = [tree for tree in trees if ctx.check_roots(tree[0])]  # a bad root skips only itself
    units: list[Unit] = []
    for path, local, tools in trees:
        units += tree_units(guard, path, local=local, tools=tools)
    reap(ctx, units, idle=TRACKED)
    finish(ctx)


def tree_units(guard: Guard, jetbrains: Path, *, local: tuple[str, ...], tools: bool) -> list[Unit]:
    """The units of one resolved JetBrains tree. `local` is the directory part that holds Transient and `~`.

    `tools` says whether the tree has `dotnet-cmd` and `TestTools`.
    """
    errors = guard.ctx.errors
    if guard.real_dir(jetbrains) is None:
        return []
    units: list[Unit] = []
    if tools:
        for name in ("dotnet-cmd", "TestTools"):
            if root := guard.real_dir(jetbrains, name):
                units += children(root, errors=errors)
    if root := guard.real_dir(jetbrains, "BuildCache"):
        units += at_depth(root, 2, dirs_only=True, errors=errors)
    if root := guard.real_dir(jetbrains, *local, "Transient"):
        units += transient_units(guard, root)
    if root := guard.real_dir(jetbrains, *local, "~", "NugetLocalRestore"):
        units += nuget_units(guard.ctx, root)
    return units


def transient_units(guard: Guard, transient: Path, depth: int = 0) -> list[Unit]:
    """The entries three levels below `transient`, in one walk. `depth` counts the levels entered.

    A NugetLocalRestore or SolutionCaches directory at level 1, 2 or 3 gives finer units.
    A file with one of these names is an ordinary unit at level 3 and skipped above it.
    A directory below a level-3 entry belongs to that entry.
    A symlink at level 1 or 2 is warned about and skipped. A symlink at level 3 is a unit that the
    chore removes, except one with one of these names: it is warned about and skipped.
    """
    units: list[Unit] = []
    for path in children(transient, errors=guard.ctx.errors):
        if depth == 2 and path.name not in _FINE:
            units.append(path)
            continue
        kind = guard.kind(path)
        if kind is None:
            continue
        if kind != stat.S_IFDIR:
            if depth == 2:
                units.append(path)
        elif path.name == "SolutionCaches":
            units += children(path, errors=guard.ctx.errors)
        elif path.name == "NugetLocalRestore":
            units += nuget_units(guard.ctx, path)
        else:
            units += transient_units(guard, path, depth + 1)
    return units


def nuget_units(ctx: Context, root: Path) -> list[Unit]:
    """Each package directory with its marker, marker first. A lone entry is a unit by itself."""
    entries = children(root, errors=ctx.errors)
    names = {path.name for path in entries}
    units: list[Unit] = []
    for path in entries:
        if path.name.endswith(_MARKER):
            package = root / path.name.removesuffix(_MARKER)
            units.append(Group((path, package)) if package.name in names else path)
        elif path.name + _MARKER not in names:
            units.append(path)
    return units


if __name__ == "__main__":
    main()
