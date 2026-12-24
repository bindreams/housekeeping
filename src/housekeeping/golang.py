"""Rules of the Go standard library that Go tools follow, so a chore can find where they put files."""

import os
import sys
from pathlib import Path

from housekeeping.config import absolute_from_env


def user_cache_dir(platform: str = sys.platform) -> Path:
    """Go's `os.UserCacheDir`. A ValueError is where Go returns an error, or a relative path.

    Read from `src/os/file.go` at tag go1.24.2, the toolchain of bazelisk v1.29.0 (diffoci v0.1.8
    needs go 1.24.0). Tag go1.25.0 has the same function.
    macOS: `$HOME/Library/Caches`. Windows: `%LocalAppData%`, an error when empty. Go accepts a
    relative value there. This function does not. Any other platform is Unix: a non-empty
    `$XDG_CACHE_HOME` (an error when relative), else `$HOME/.cache`.
    An empty `$HOME` is an error, where `Path.home()` would ask the password database.
    """
    if platform == "win32":
        if local := absolute_from_env("LOCALAPPDATA"):
            return local
        raise ValueError("%LocalAppData% is not defined.")
    home = os.environ.get("HOME")
    if platform == "darwin":
        if not home:
            raise ValueError("$HOME is not defined.")
        return Path(home) / "Library" / "Caches"
    if xdg := absolute_from_env("XDG_CACHE_HOME"):
        return xdg
    if not home:
        raise ValueError("Neither $XDG_CACHE_HOME nor $HOME are defined.")
    return Path(home) / ".cache"
