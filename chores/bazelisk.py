#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the Bazelisk downloads: the entries two levels below `<root>/downloads`.

Config key: `root` (the Bazelisk home). Default: `BAZELISK_HOME_<OS>`, else `BAZELISK_HOME`,
else `<user cache>/bazelisk`. This is `getBazeliskHome` in bazelisk v1.29.0 (`core/core.go`),
with `~` and `$VAR` expanded as it does (go-homedir v1.1.0 `Expand`, Go 1.25 `os.ExpandEnv`).
`<user cache>` is Go's `os.UserCacheDir`: `~/Library/Caches` on macOS, and on Linux
`$XDG_CACHE_HOME` (an error when relative), else `~/.cache`. On Windows it is `%LOCALAPPDATA%` (an
error when empty, and here also when relative).

Bazelisk looks each variable up in the environment, then in the workspace `.bazeliskrc`, then in
`~/.bazeliskrc` (`config/config.go`). The chore reads `~/.bazeliskrc` through `read_foreign` and
parses it as `parseFileConfig` does. It cannot find a workspace `.bazeliskrc` without a scan, so
set `root` for one. An unreadable file or one of more than 1 MiB gives a warning and no value.
`downloads/sha256/<digest>` holds the binaries, `downloads/metadata/<fork>` the digest files,
`downloads/_tmp` the partial downloads. Bazelisk downloads a missing binary again.
"""

import os
import sys
from pathlib import Path

from housekeeping import TRACKED
from housekeeping.files import read_foreign
from housekeeping.golang import user_cache_dir
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Guard, Unit, children, resolve_root


def main() -> None:
    ctx = Context.start("bazelisk")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        try:
            root = default_root()
        except ValueError as error:
            ctx.fail(f"bazelisk: {error}")
            finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    reap(ctx, download_units(Guard(ctx), root), idle=TRACKED)
    finish(ctx)


_RC_LIMIT = 1 << 20
# Go's unicode.IsSpace. Python's str.strip() also removes U+001C to U+001F.
_GO_SPACE = "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"


def default_root(platform: str = sys.platform) -> Path:
    """The Bazelisk home. A ValueError names the variable that Bazelisk would fail on."""
    goos = {"darwin": "darwin", "win32": "windows"}.get(platform, "linux")
    rc: dict[str, str] | None = None
    for name in (f"BAZELISK_HOME_{goos.upper()}", "BAZELISK_HOME"):
        value = os.environ.get(name)
        if not value:
            rc = parse_rc() if rc is None else rc
            value = rc.get(name)
        if value:
            expanded = go_expand_env(go_expand_home(value, name))
            if not Path(expanded).is_absolute():
                raise ValueError(f"{name} must be an absolute path, not {value!r}.")
            return Path(expanded)
    return user_cache_dir(platform) / "bazelisk"  # Bazelisk fails where Go does


def parse_rc() -> dict[str, str]:
    """The settings of `~/.bazeliskrc` as `parseFileConfig` reads them. No file gives {}."""
    text = read_foreign(Path.home() / ".bazeliskrc", _RC_LIMIT)
    settings: dict[str, str] = {}
    for line in (text or "").split("\n"):
        key, separator, value = line.partition("=")
        if not line.startswith("#") and separator:
            settings[key.strip(_GO_SPACE)] = value.strip(_GO_SPACE)
    return settings


def go_expand_home(path: str, name: str) -> str:
    """go-homedir `Expand`: only a leading `~` or `~/` counts, and the result is cleaned.

    It takes `HOME` first on every platform. `Path.home()` never does on Windows.
    """
    if not path.startswith("~"):
        return path
    if len(path) > 1 and path[1] not in "/\\":
        raise ValueError(f"{name} cannot expand a user-specific home directory: {path!r}.")
    return os.path.normpath((os.environ.get("HOME") or str(Path.home())) + path[1:])


_SPECIAL = "*#$@!?-0123456789"


def go_expand_env(text: str) -> str:
    """Go's `os.ExpandEnv`. An unset variable is empty. A bad `${` is dropped."""
    out: list[str] = []
    start = 0
    index = 0
    while index < len(text):
        if text[index] == "$" and index + 1 < len(text):
            out.append(text[start:index])
            name, width = _shell_name(text[index + 1 :])
            if name:
                out.append(os.environ.get(name, ""))
            elif width == 0:
                out.append("$")
            index += width
            start = index + 1
        index += 1
    return "".join(out) + text[start:]


def _shell_name(text: str) -> tuple[str, int]:
    """The name at the start of `text` and the number of characters it uses (`getShellName`)."""
    if text[0] == "{":
        if len(text) > 2 and text[1] in _SPECIAL and text[2] == "}":
            return text[1], 3
        end = text.find("}", 1)
        if end == -1:
            return "", 1
        if end == 1:
            return "", 2
        return text[1:end], end + 1
    if text[0] in _SPECIAL:
        return text[0], 1
    width = 0
    while width < len(text) and (
        text[width] == "_" or (text[width].isascii() and text[width].isalnum())
    ):
        width += 1
    return text[:width], width


def download_units(guard: Guard, root: Path) -> list[Unit]:
    """The entries two levels below `root/downloads`, in each real directory of level one.

    `root` is resolved.
    """
    errors = guard.ctx.errors
    units: list[Unit] = []
    if (downloads := guard.real_dir(root, "downloads")) is None:
        return units
    for top in children(downloads, errors=errors):
        if guard.real_dir(top):
            units += children(top, errors=errors)
    return units


if __name__ == "__main__":
    main()
