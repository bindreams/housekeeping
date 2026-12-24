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

import errno
import os
import re
import stat
import tomllib
from pathlib import Path

from housekeeping import TRACKED, log, trash
from housekeeping.files import read_foreign
from housekeeping.platform import InUse, lstat
from housekeeping.reap import Context, finish, reap
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import Group, Guard, Unit, children, resolve_root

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
    guard = Guard(ctx)
    toolchains = layout(guard, root)
    units = candidates(ctx, guard, toolchains) if toolchains else []
    if not units:
        finish(ctx)
    try:
        exe = tool("rustup", ctx.section().get("executable"))
        default = default_toolchain(exe, root, toolchains)
    except (ToolNotFound, ToolFailed, ValueError) as error:
        ctx.fail(f"rustup: {error}")
        finish(ctx)
    units = [unit for unit in units if unit.name != default]
    reap(ctx, units, idle=TRACKED, delete=lambda unit: remove_toolchain(ctx, root, unit))
    finish(ctx)


def rustup_home(ctx: Context) -> Path | None:
    """`$RUSTUP_HOME`, else `~/.rustup`. An empty variable counts as unset. None after an error."""
    value = os.environ.get("RUSTUP_HOME")
    if not value:
        return Path.home() / ".rustup"
    if not Path(value).is_absolute():
        ctx.fail(f"rustup: RUSTUP_HOME must be an absolute path, not {value!r}.")
        return None
    return Path(value)


def layout(guard: Guard, root: Path) -> Path | None:
    """The `toolchains` directory, if the chore may work in `root`.

    The root is resolved already. It and its `toolchains` and `update-hashes` must be real
    directories. A symlink is warned about. With a symlinked `update-hashes` the chore keeps
    every toolchain, because it cannot remove a hash that it must not follow. A missing
    `update-hashes` is fine. Another lstat error is reported, and the result is None.
    """
    toolchains = guard.real_dir(root, "toolchains")
    if toolchains is None or not guard.dir_or_missing(root / "update-hashes"):
        return None
    return toolchains


def candidates(ctx: Context, guard: Guard, toolchains: Path) -> list[Unit]:
    """The real directories with a dist name. A symlink is warned about, never a unit."""
    return [
        path
        for path in children(toolchains, errors=ctx.errors)
        if guard.kind(path) == stat.S_IFDIR and is_dist(guard, path)
    ]


def is_dist(guard: Guard, path: Path) -> bool:
    """True for a toolchain that rustup installed: a dist name and a manifest that lists its target.

    A custom or copied toolchain has no such manifest, even when its name looks like a dist
    name. rustup cannot install it again, so the chore keeps it. Any doubt keeps it too, and an
    lstat error other than a missing path is reported.
    """
    found = _CHANNEL.fullmatch(path.name)
    if found is None:
        return False
    # lstat each step: a symlinked `lib` or `rustlib` is not a real toolchain tree.
    steps = [(path / parent, stat.S_ISDIR) for parent in reversed(MANIFEST.parents[:-1])]
    for step, is_kind in [*steps, (path / MANIFEST, stat.S_ISREG)]:
        mode = guard.mode(step)
        if mode is None or not is_kind(mode):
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
    try:
        lstat(toolchains / name)
    except OSError as error:
        message = f"Cannot find the default toolchain {name} in {toolchains}: {error.strerror}."
        raise ValueError(message) from error
    return name


def remove_toolchain(ctx: Context, root: Path, unit: Path) -> bool | str:
    """Remove the update hash and the toolchain. Both go or both stay.

    The hash goes first: a toolchain without its hash is whole, and rustup handles it. A hash
    without its toolchain would make rustup think that the toolchain is up to date. When the
    toolchain cannot move and the hash cannot go back, the hash is lost and the toolchain stays.
    That is InUse if a use refused the move, else an OSError. With InUse, a trash entry that cannot
    be deleted is an error in `ctx`.

    Without a trash directory on their file system both stay: a delete in place that fails leaves
    a sibling in `toolchains`, which rustup lists as a toolchain until the next purge.
    """
    hash_file = root / "update-hashes" / unit.name
    paths = (hash_file, unit) if has_hash(hash_file) else (unit,)
    toolchain = len(paths) - 1
    try:
        outcome = trash.remove(Group(paths), ctx.config, in_place=False)
    except trash.Leftover as error:
        if toolchain in error.removed:
            raise
        undeleted = [each for each in error.others if isinstance(each, trash.Leftover)]
        refusal = next((each for each in error.others if each not in undeleted), None)
        reasons = [str(each) for each in (error, *error.others)]
        if refusal is None and Guard(ctx).mode(unit) is not None:  # `trash.remove` names no reason
            reasons.append("no trash dir on the file system of the toolchain")
        message = f"only the update hash of {unit} was removed: {'; '.join(reasons)}"
        if isinstance(refusal, InUse):
            log.warning(message)
            for each in undeleted:
                ctx.fail(f"{unit}: {each}", each.filename)
            raise refusal from error
        raise OSError(message) from error
    if outcome.kept:
        return "no trash dir on its file system"
    if toolchain not in outcome.removed:
        raise trash.Vanished(errno.ENOENT, os.strerror(errno.ENOENT), str(unit))
    return True


def has_hash(path: Path) -> bool:
    """False for a missing file. Anything but a regular file is an error: rustup made no such hash."""
    try:
        mode = lstat(path).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise OSError(errno.EINVAL, "not a regular file", str(path))
    return True


if __name__ == "__main__":
    main()
