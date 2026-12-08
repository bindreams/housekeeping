"""Find the paths that a running process of this user uses."""

from pathlib import Path

from housekeeping import platform
from housekeeping.platform import InUseUnknown

__all__ = ["InUseUnknown", "in_use", "used_paths"]


def used_paths() -> frozenset[str]:
    """Used paths and every directory above them. Raises InUseUnknown.

    A process that hides its open files is skipped, and the check logs one line for it.
    """
    found = platform.used_paths()
    paths = set(found)
    for path in found:
        paths.update(str(parent) for parent in Path(path).parents)
    return frozenset(paths)


def in_use(unit: Path, paths: frozenset[str]) -> bool:
    return platform.canonical(str(unit)) in paths
