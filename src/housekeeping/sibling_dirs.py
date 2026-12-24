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
from contextlib import suppress
from pathlib import Path

from housekeeping import platform
from housekeeping.config import state_dir
from housekeeping.state import write_atomically

_RECORD_NAME = re.compile(r"[0-9a-f]{64}")


_Identity = tuple[int, int, int]

# The records whose names this process has synced. On macOS each sync flushes the whole drive, and a
# chore can delete tens of thousands of units in place. A record that the user deleted and another
# run wrote again has another identity: its name, and that of the directory, may not be synced.
_durable: dict[Path, _Identity] = {}


def remember(parent: Path) -> None:
    """Record the directory, given by its real path. On return the record survives a power loss.

    The exception is a new state directory: its name in its parent is not synced.
    """
    path = os.fsencode(parent)
    record = _directory() / _name(path)
    try:
        recorded(record)
    except OSError:  # missing, or damaged, which would hide the sibling from every purge
        write_atomically(record, path)
    seen = {record: _identity(record)}  # before the sync, which covers nothing that comes later
    if _durable.get(record) == seen[record]:
        return
    if not _durable:
        # Runs before this one can have left records that they did not sync. One sync is for all.
        for other in records():
            with suppress(FileNotFoundError):  # the user deleted it just now
                seen[other] = _identity(other)
    _sync(record.parent)
    _sync(state_dir())
    _durable.update(seen)


def _identity(record: Path) -> _Identity:
    info = record.stat()  # the time too, because a new file can get the inode of a deleted one
    return info.st_dev, info.st_ino, info.st_ctime_ns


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
