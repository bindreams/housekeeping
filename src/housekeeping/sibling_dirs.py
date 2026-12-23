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


# The records, and their directory, whose names this process has synced. On macOS each sync
# flushes the whole drive, and a chore can delete tens of thousands of units in place.
_durable: set[Path] = set()


def remember(parent: Path) -> None:
    """Record the directory, given by its real path. On return the record survives a power loss."""
    path = os.fsencode(parent)
    directory = _directory()
    record = directory / _name(path)
    try:
        recorded(record)
    except OSError:  # missing, or damaged, which would hide the sibling from every purge
        _durable.discard(record)
        if _make(directory):
            _durable.discard(directory)
        write_atomically(record, path)
    if directory not in _durable:
        # Runs before this one can have left records that they did not sync. One sync is for all.
        found = records()
        _sync(directory)
        _sync(state_dir())
        _durable.update([directory, *found])
    elif record not in _durable:
        _sync(directory)
        _durable.add(record)


def _make(directory: Path) -> bool:
    """Whether the directory was missing, for example because the user deleted it during the run."""
    directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        directory.mkdir()
    except FileExistsError:
        return False
    return True


def _sync(directory: Path) -> None:
    with platform.open_dir(directory, grantable=False) as opened:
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
