#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the idle toolchains of rustup.

Config keys: `root` (the rustup home, default `$RUSTUP_HOME`, else `~/.rustup`) and
`executable` (the rustup binary).

The chore removes only a real directory in `<root>/toolchains` that rustup installed. Its name
is a dist name, `<stable|beta|nightly|X.Y[.Z][-beta[.N]]>[-YYYY-MM-DD]-<target>`. It holds
`lib/rustlib/multirust-channel-manifest.toml` as a regular file, and that manifest lists
`<target>` as a target of the `rust` package. The chore keeps the default toolchain, every
symlink (`rustup toolchain link` makes one) and everything else. A custom toolchain, such as
the `esp` of espup, cannot be installed again by rustup.
"""

import os
import re
import stat
import tomllib
from contextlib import suppress
from pathlib import Path

from housekeeping import TRACKED, log, trash
from housekeeping.config import Config
from housekeeping.files import read_foreign
from housekeeping.reap import Context, finish, reap
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import Unit, children, resolve_root

# The name pattern of rustup: `ParsedToolchainDesc` in src/dist/mod.rs at tag 1.29.1 of
# https://github.com/rust-lang/rustup. The chore does not parse the target with rustup's lists,
# because a newer rustup knows more targets. It asks the manifest of the toolchain instead.
_CHANNEL = re.compile(
    r"(stable|beta|nightly|[0-9]\.(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]?))?"
    r"(?:-beta(?:\.[0-9]{1,2})?)?)(?:-[0-9]{4}-[0-9]{2}-[0-9]{2})?-(.+)"
)

MANIFEST = Path("lib", "rustlib", "multirust-channel-manifest.toml")
# The real manifest is about 1 MB. A larger file is not one that rustup wrote.
MANIFEST_LIMIT = 8 * 1024 * 1024
_NO_DEFAULT = "error: no default toolchain is configured"
_DEFAULT_LINE = re.compile(r"(\S+)(?: \(.*\))?")


def main() -> None:
    ctx = Context.start("rustup")
    ctx.keys({"root": str, "executable": str})
    root = ctx.path("root", None)
    if root is None and not ctx.errors:
        root = rustup_home(ctx)
    if root is None or ctx.errors:
        finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    toolchains = layout(root)
    units = candidates(ctx, toolchains) if toolchains else []
    if not units:
        finish(ctx)
    try:
        exe = tool("rustup", ctx.section().get("executable"))
        default = default_toolchain(exe, root, toolchains)
    except (ToolNotFound, ToolFailed, ValueError) as error:
        ctx.fail(f"rustup: {error}")
        finish(ctx)
    units = [unit for unit in units if unit.name != default]
    reap(ctx, units, idle=TRACKED, delete=lambda unit: remove_toolchain(ctx.config, root, unit))
    finish(ctx)


def rustup_home(ctx: Context) -> Path | None:
    """`$RUSTUP_HOME`, else `~/.rustup`. An empty variable counts as unset. None after an error."""
    value = os.environ.get("RUSTUP_HOME")
    if not value:
        return Path.home() / ".rustup"
    if not os.path.isabs(value):
        ctx.fail(f"rustup: RUSTUP_HOME must be an absolute path, not {value!r}.")
        return None
    return Path(value)


def layout(root: Path) -> Path | None:
    """The `toolchains` directory, if the chore may work in `root`.

    The root is resolved already. It and its `toolchains` and `update-hashes` must be real
    directories. A symlink is warned about. With a symlinked `update-hashes` the chore keeps
    every toolchain, because it cannot remove a hash that it must not follow. A missing
    `update-hashes` is fine.
    """
    toolchains = root / "toolchains"
    for path, must_exist in ((root, True), (toolchains, True), (root / "update-hashes", False)):
        try:
            mode = os.lstat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            if must_exist:
                return None
            continue
        if stat.S_ISLNK(mode):
            log.warning(f"{path} is a symlink, so the chore skips it")
            return None
        if not stat.S_ISDIR(mode):
            return None
    return toolchains


def candidates(ctx: Context, toolchains: Path) -> list[Unit]:
    """The real directories with a dist name. A symlink is warned about, never a unit."""
    found: list[Unit] = []
    for path in children(toolchains, errors=ctx.errors):
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            ctx.fail(f"{path}: {error}")
            continue
        if stat.S_ISLNK(mode):
            log.warning(f"{path} is a symlink, so the chore skips it")
        elif stat.S_ISDIR(mode) and is_dist(path):
            found.append(path)
    return found


def is_dist(path: Path) -> bool:
    """True for a toolchain that rustup installed: a dist name and a manifest that lists its target.

    A custom or copied toolchain has no such manifest, even when its name looks like a dist
    name. rustup cannot install it again, so the chore keeps it. Any doubt keeps it too.
    """
    found = _CHANNEL.fullmatch(path.name)
    if found is None:
        return False
    try:
        # lstat each step: a symlinked `lib` or `rustlib` is not a real toolchain tree.
        for parent in reversed(MANIFEST.parents[:-1]):
            if not stat.S_ISDIR(os.lstat(path / parent).st_mode):
                return False
        if not stat.S_ISREG(os.lstat(path / MANIFEST).st_mode):
            return False
    except OSError:
        return False
    return found[2] in manifest_targets(path / MANIFEST)


def manifest_targets(manifest: Path) -> set[str]:
    """The targets of the `rust` package in a channel manifest, empty when it cannot be read.

    The key path is `pkg.rust.target.<target>`: `Manifest::packages` (renamed `pkg`),
    `Package::targets` (renamed `target`) and `query_components`, which looks up the `rust`
    package for the target of the toolchain. Source: src/dist/manifest.rs at tag 1.29.1 of
    https://github.com/rust-lang/rustup.
    """
    text = read_foreign(manifest, MANIFEST_LIMIT)
    if text is None:
        return set()
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError):  # TOMLDecodeError, a long integer, deep nesting
        log.warning(f"{manifest} is not valid TOML, so the chore keeps its toolchain")
        return set()
    for key in ("pkg", "rust", "target"):
        data = data.get(key) if isinstance(data, dict) else None
    if not isinstance(data, dict):
        return set()
    # `*` is the wildcard of a package that fits every host, not the target of a toolchain.
    return {target for target, value in data.items() if isinstance(value, dict) and target != "*"}


def default_toolchain(exe: Path, root: Path, toolchains: Path) -> str | None:
    """The name of the default toolchain, or None when none is configured.

    Any other failure raises: the chore must not guess which toolchain to keep.
    """
    env = {**os.environ, "RUSTUP_HOME": str(root)}
    try:
        text = run_tool(exe, "default", env=env).stdout
    except ToolFailed as error:
        if error.returncode == 1 and _NO_DEFAULT in error.stderr:
            return None
        raise
    found = _DEFAULT_LINE.fullmatch(text.strip())
    if found is None or Path(found[1]).name != found[1] or found[1] in (".", ".."):
        raise ValueError(f"Cannot read the default toolchain from {text.strip()!r}.")
    name = found[1]
    if not os.path.lexists(toolchains / name):
        raise ValueError(f"The default toolchain {name} has no directory in {toolchains}.")
    return name


def remove_toolchain(config: Config, root: Path, unit: Path) -> bool | str:
    """Remove the update hash, then the toolchain.

    The order matters: a toolchain without its hash is whole, and rustup handles it. A hash
    without its toolchain would make rustup think that the toolchain is up to date. Without a
    trash directory on the file system of the toolchain, the toolchain stays, because a
    delete in place can leave it half removed.
    """
    with suppress(FileNotFoundError):
        os.unlink(root / "update-hashes" / unit.name)
    if trash.remove(unit, config, in_place=False):
        return True
    return "no trash dir on its file system"


if __name__ == "__main__":
    main()
