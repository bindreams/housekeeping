"""Find when a unit was last used, and re-arm atime so the next read shows."""

import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from housekeeping import log, platform
from housekeeping.platform import Dir


@dataclass(frozen=True)
class Seen:
    last_used: float | None
    size: int
    atime_tracked: bool  # False on a noatime mount
    unresettable: bool  # a file's atime could not be reset


def look(path: Path, *, now: float, reset: bool) -> Seen:
    """Gather evidence for the unit. With reset, re-arm the atime of each file that was read."""
    path = Path(path)
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return Seen(None, 0, True, False)
    is_link = stat.S_ISLNK(top.st_mode)
    # The evidence of a link lives in its parent directory, so that file system counts.
    tracked = _tracked(path.parent if is_link else path)
    walk = _Walk(now, reset)
    if is_link:
        walk.note(top.st_mtime)
    elif stat.S_ISREG(top.st_mode) or stat.S_ISDIR(top.st_mode):
        walk.top(path, top)
    return Seen(walk.newest, walk.size, tracked, walk.unresettable)


def last_used(looks: Iterable[Seen], *, now: float) -> tuple[float | None, bool]:
    """Return the newest use over the looks, and whether atime is tracked for all of them.

    A look with an unresettable file counts as a use now. Untracked gives (None, False).
    """
    looks = list(looks)
    if not all(seen.atime_tracked for seen in looks):
        return None, False
    if any(seen.unresettable for seen in looks):
        return now, True
    return max((seen.last_used for seen in looks if seen.last_used is not None), default=None), True


@dataclass
class _Frame:
    dir: Dir
    pending: list[tuple[str, os.stat_result]] = field(default_factory=list)  # subdirs to enter


class _Walk:
    def __init__(self, now: float, reset: bool) -> None:
        self.now = now
        self.reset = reset
        self.newest: float | None = None
        self.size = 0
        self.unresettable = False
        self.hidden = False  # an entry of the current directory cannot be seen

    def note(self, *times: float) -> None:
        for value in times:
            if value <= self.now and (self.newest is None or value > self.newest):
                self.newest = value

    def top(self, path: Path, info: os.stat_result) -> None:
        """Look at a regular file or a directory that lstat found."""
        if stat.S_ISDIR(info.st_mode):
            opening = lambda: platform.open_dir(path, grantable=False, seen=info)
            top = self.open_dir(path, info, opening)
            if top is not None:
                self.tree(top)
            return
        if not self.reset:
            self.count(info)
            return
        try:  # the re-arm reaches the file through its parent
            parent = platform.open_dir(path.parent, grantable=False)
        except (FileNotFoundError, NotADirectoryError):  # the unit vanished with its parent
            return
        with parent:
            self.file(parent, path.name, info)

    def tree(self, top: Dir) -> None:
        """Walk relative to open directories, without recursion. Never enter a swapped-in symlink.

        A directory that cannot be read or searched counts by its own times, noted from
        its parent. The walk skips its contents. The walk closes a directory before it
        enters the directory's last subdirectory, so a deep chain holds one open at a time.
        """
        stack: list[_Frame] = []  # the directories that still have subdirectories to enter
        try:
            self.enter(stack, top)
            while stack:
                frame = stack[-1]
                if not frame.pending:
                    stack.pop()
                    frame.dir.close()
                    continue
                name, info = frame.pending.pop()
                child = self.open_dir(
                    frame.dir.path / name, info, partial(frame.dir.open, name, info)
                )
                if not frame.pending:
                    stack.pop()
                    frame.dir.close()
                if child is not None:
                    self.enter(stack, child)
        finally:
            for frame in stack:
                frame.dir.close()

    def open_dir(
        self, path: Path, info: os.stat_result, opening: Callable[[], Dir | None]
    ) -> Dir | None:
        """Open a directory that lstat found. None if it vanished, was swapped or is unreadable."""
        try:
            return opening()
        except FileNotFoundError:
            return None
        except PermissionError:
            self.note(info.st_mtime, info.st_ctime)  # the parent did this, but the top has none
            log.debug(f"{path} cannot be read, so its contents are skipped")
            return None

    def enter(self, stack: list[_Frame], current: Dir) -> None:
        """Push the directory with its real subdirectories. Handle its files here."""
        frame = _Frame(current)
        stack.append(frame)
        info = current.stat()
        self.note(info.st_mtime, info.st_ctime)
        self.hidden = not _searchable(current)
        if not self.hidden:
            try:
                names = current.names()
            except (FileNotFoundError, PermissionError):
                names = []
                self.hidden = True
            for name in names:
                entry = self.entry(current, name)
                if entry is None:
                    continue
                if stat.S_ISDIR(entry.st_mode):
                    self.note(entry.st_mtime, entry.st_ctime)
                    frame.pending.append((name, entry))
                elif stat.S_ISREG(entry.st_mode):
                    self.file(current, name, entry)
        if self.hidden:
            frame.pending.clear()
            log.debug(f"{current.path} cannot be searched, so its contents are skipped")

    def entry(self, parent: Dir, name: str) -> os.stat_result | None:
        """None for an entry that vanished, or that a directory without search permission hides."""
        try:
            return parent.lstat(name)
        except FileNotFoundError:
            return None
        except PermissionError:
            self.hidden = True
            return None

    def file(self, parent: Dir, name: str, info: os.stat_result) -> None:
        """Count a regular file. A file that vanished before its re-arm is skipped."""
        try:
            if self.reset and not parent.rearm_atime(name, info):
                self.unresettable = True
        except FileNotFoundError:
            return
        self.count(info)

    def count(self, info: os.stat_result) -> None:
        self.size += info.st_size
        self.note(info.st_atime, info.st_mtime)


def _searchable(directory: Dir) -> bool:
    """Probe search permission. Without it, lstat of an entry fails."""
    try:
        directory.lstat(".")
    except PermissionError:
        return False
    return True


def _tracked(path: Path) -> bool:
    try:
        return platform.atime_tracked(path)
    except FileNotFoundError:
        return True
