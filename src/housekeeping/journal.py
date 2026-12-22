"""The journal of siblings: units that are deleted beside their own path.

A unit without a trash directory on its file system is renamed to a sibling in its own parent.
No chore lists that sibling later, so an entry in <state>/trash-journal records it first, and
`purge` finishes what a failed or killed delete left.

An entry is named with the hex of its sibling. It holds the path of the sibling, a NUL, the inode
of the parent directory and a NUL. It never changes once written, and it goes only while its lock
is held. It is written before its lock is taken, because a lock on Windows also blocks a write
through another handle.
"""

import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from housekeeping import log, platform
from housekeeping.config import state_dir

SIBLING_PREFIX = ".housekeeping-trash-"
_CONTENT = re.compile(rb"(.+)\0([0-9]+)\0", re.DOTALL)


def directory() -> Path:
    return state_dir() / "trash-journal"


@contextmanager
def sibling(unit: Path) -> Iterator[Path]:
    """Yield a free path beside the unit, with an entry that is locked until the exit.

    The entry then goes if nothing is left at that path. Otherwise it stays for `purge`.
    """
    directory().mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = unit.parent.absolute()
    inode = os.stat(parent).st_ino
    while True:
        name = secrets.token_hex(8)
        entry, target = directory() / name, parent / f"{SIBLING_PREFIX}{name}"
        with open(entry, "xb") as out:
            out.write(b"%s\0%d\0" % (os.fsencode(target), inode))
            out.flush()
            os.fsync(out.fileno())
        # The state directory too: this call, or another chore a moment ago, may have made the journal.
        for made_in in (directory(), state_dir()):
            with platform.open_dir(made_in, grantable=False) as opened:
                opened.sync()
        with _locked_size(entry) as size:
            if size is None:
                continue  # a purge took the entry between its creation and its lock
            try:
                yield target
            finally:
                try:
                    _settle(entry, target, inode)
                except OSError as error:
                    log.debug(f"the journal entry {entry} stays for the next purge: {error}")
            return


@contextmanager
def claim(entry: Path) -> Iterator[Path | None]:
    """Yield the sibling that the entry left behind, locked, or None when there is none to delete.

    After the caller deleted it, the entry goes. An error keeps the entry.
    """
    try:
        data = entry.read_bytes()
    except FileNotFoundError:
        yield None
        return
    with _locked_size(entry) as size:
        if size != len(data):  # locked, gone, or completed after the read: its writer is at work
            yield None
            return
        found = _CONTENT.fullmatch(data)
        target = Path(os.fsdecode(found[1])) if found else None
        if target is None or target.name != f"{SIBLING_PREFIX}{entry.name}":
            entry.unlink()  # not completely written, so its unit has not moved
            yield None
            return
        yield target if _exists(target) else None
        _settle(entry, target, int(found[2]))


@contextmanager
def _locked_size(entry: Path) -> Iterator[int | None]:
    """Hold the lock of the entry and yield its size. None: it is locked elsewhere, or gone."""
    with platform.try_lock(entry, create=False) as held:
        size = None
        if held:
            try:
                size = platform.lstat(entry).st_size
            except FileNotFoundError:
                pass
        yield size


def _exists(path: Path) -> bool:
    try:
        platform.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _settle(entry: Path, target: Path, inode: int) -> None:
    """Remove the entry if its sibling is gone. The caller holds the lock of the entry.

    A sibling on an unmounted volume also looks gone. So the parent must be the recorded
    directory, and it is held open while the sibling is looked up in it.
    """
    try:
        parent = platform.open_dir(target.parent, grantable=False)
    except (FileNotFoundError, NotADirectoryError):
        parent = None
    if parent is not None:
        with parent:
            if parent.stat().st_ino == inode:
                try:
                    parent.lstat(target.name)
                except FileNotFoundError:
                    entry.unlink()
                return
    log.debug(f"{target.parent} is not the directory that {entry} records, so the entry stays")
