"""The directories where units are deleted beside their own path.

A unit without a trash directory on its file system is renamed to a sibling in its own parent. No
chore lists that sibling later, so a record of the parent comes first, and every `purge` looks
there. A record is never removed: that a sibling is gone for good cannot be known, because its disk
can be away, or a power loss can bring it back.

A record is <state>/sibling-dirs/<sha256 of the path>, and holds the path.
"""

import hashlib
import os
import re
from pathlib import Path

from housekeeping import platform
from housekeeping.config import state_dir
from housekeeping.state import write_atomically

_RECORD_NAME = re.compile(r"[0-9a-f]{64}")


def remember(parent: Path) -> None:
    """Record the directory, given by its real path. On return the record survives a power loss."""
    path = os.fsencode(parent)
    record = _directory() / _name(path)
    try:
        recorded(record)
    except OSError:  # missing, or damaged, which would hide the sibling from every purge
        write_atomically(record, path)
    # Also for a valid record: the run that wrote it may not have synced it yet.
    for changed in (_directory(), state_dir()):
        with platform.open_dir(changed, grantable=False) as opened:
            opened.sync()


def records() -> list[Path]:
    try:
        names = os.listdir(_directory())
    except FileNotFoundError:
        return []
    return [_directory() / name for name in sorted(names) if _RECORD_NAME.fullmatch(name)]


def recorded(record: Path) -> Path:
    """The directory that the record holds. Raises OSError also when its content is damaged."""
    path = record.read_bytes()
    if _name(path) != record.name:
        raise OSError("the record is damaged, so its directory is not known")
    return Path(os.fsdecode(path))


def _directory() -> Path:
    return state_dir() / "sibling-dirs"


def _name(path: bytes) -> str:
    return hashlib.sha256(path).hexdigest()
