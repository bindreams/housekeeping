"""What every platform shares: types, the wait for a chore, the psutil reads of the snapshot."""

import errno
import os
import signal
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from multiprocessing import connection
from pathlib import Path
from typing import NamedTuple, Protocol, Self

import psutil

from housekeeping import log

DENIES_ACCESS = "The process denies access."  # a cause for BlindSpots
SKIP = (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied)
# psutil raises SystemError on macOS for a process whose command line it cannot read.
DENIED_BY_PSUTIL = (psutil.AccessDenied, SystemError)


class Note(NamedTuple):
    """Something for the caller to log."""

    level: int  # of `logging`
    message: str


class InUseUnknown(Exception):
    """The list of used paths is not known, so the chore must delete nothing."""


class GrantFailed(OSError):
    """The permission fix before a retry failed. Not FileNotFoundError: the entry is still there."""


class InUse(OSError):
    """The platform refused to move, open or remove something because a process uses it."""


class Dir(Protocol):
    """An open directory. Its entries are reached relative to it, never through a swapped path."""

    path: Path  # for messages only

    def stat(self) -> os.stat_result:
        """The directory's own stat."""
        ...

    def names(self) -> list[str]:
        """The entry names."""
        ...

    def lstat(self, name: str) -> os.stat_result:
        """An entry's stat, by the rule of platform.lstat: a link is not followed.

        Raises InUse for an entry that another process is deleting.
        """
        ...

    def open(self, name: str, seen: os.stat_result) -> "Dir | None":
        """The child directory that `seen` (from lstat) describes.

        Raises FileNotFoundError when the entry vanished. None when another object stands at the
        name: a swapped directory, a link, a file. The child is grantable. Raises InUse when a
        process keeps the entry to itself, as unlink and rmdir do.
        """
        ...

    def unlink(self, name: str) -> None:
        """Remove a non-directory entry. If refused, apply the platform's fix and retry once.

        POSIX: the fix adds u+rwx to this directory, and only if it was opened grantable.
        """
        ...

    def rmdir(self, name: str) -> None:
        """Remove an empty directory entry, with the same retry as unlink."""
        ...

    def grant(self, name: str | None = None) -> None:
        """Make the entry `name`, or this directory, listable and openable by its owner.

        This directory itself changes only if it was opened grantable.
        """
        ...

    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        """After a walk read a file's times, make the next read of it show. False: it could not."""
        ...

    def sync(self) -> None:
        """Make the entries created in this directory survive a power loss."""
        ...

    def close(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, *exc: object) -> None: ...


# Seconds. One wait ends at the latest after 49 days on Windows, and after 24 on POSIX.
_LONGEST_WAIT = 86400.0


def ends_within(timeout: float, end: int, signals: socket.socket) -> bool:
    """Whether the chore ends in this time. `end` is ready once it has.

    A signal ends the wait when its handler raises. Python runs the handler only after the wait of
    the system has returned, so a signal wakes it through `signals`, from `woken_by_signals`.
    """
    deadline = time.monotonic() + timeout
    while True:
        left = min(max(deadline - time.monotonic(), 0), _LONGEST_WAIT)
        ready = connection.wait([end, signals], left)
        if end in ready:
            return True
        if signals in ready:
            signals.recv(4096)
        elif time.monotonic() >= deadline:
            return False


@contextmanager
def woken_through(
    socket_pair: Callable[[], tuple[socket.socket, socket.socket]],
) -> Iterator[socket.socket]:
    """The `woken_by_signals` of each platform, which hands in its way to make two connected sockets.

    It yields a socket that has data once a signal with a handler arrived.

    Enter and leave it only while no handler raises. Otherwise Python can keep the number of the
    closed descriptor, and write to whatever file gets it next.
    """
    reader, writer = socket_pair()
    with reader, writer:
        writer.setblocking(False)
        previous = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        try:
            yield reader
        finally:
            signal.set_wakeup_fd(previous)


@dataclass
class Denials:
    """What one process hides from the snapshot."""

    owner: bool = False  # whose process it is
    sources: bool = False  # something that it uses


def call(proc: psutil.Process, method: str, denied: Denials | None = None):
    """Call a psutil method. A gone process gives None. A denied one also gives None and is noted."""
    try:
        return getattr(proc, method)()
    except DENIED_BY_PSUTIL:
        if denied is not None:
            denied.sources = True
        return None
    except SKIP:
        return None
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:  # psutil lets this through for cwd and exe
            raise InUseUnknown(
                f"The {method} of process {proc.pid} is too long to read."
            ) from error
        raise


def argument_paths(
    proc: psutil.Process, denied: Denials, canonical: Callable[[str], str]
) -> set[str]:
    """The absolute paths on the command line that exist, in the form `canonical` gives."""
    found: set[str] = set()
    for arg in call(proc, "cmdline", denied) or ():
        if os.path.isabs(arg) and os.path.lexists(arg):
            found.add(canonical(arg))
    return found


def command(proc: psutil.Process) -> str:
    """The process name, or the program of its command line. Arguments can hold secrets."""
    try:
        if name := proc.name():
            return name
    except (psutil.Error, SystemError):
        pass
    try:
        if program := proc.cmdline()[:1]:
            return program[0]
    except (psutil.Error, SystemError):
        pass
    return "command not readable"


class BlindSpots:
    """Logs which processes a snapshot could not see whole."""

    def __init__(self) -> None:
        self._unknown: list[str] = []  # the `command` of each process whose owner is unknown

    def record(
        self, proc: psutil.Process, denied: Denials, *, unseen: str, cause: str | None
    ) -> None:
        """Log one line for a process that has a `cause`. `unseen` names what the snapshot of this
        platform reads of a process. One whose owner is unknown is only in the line of `log_unknown`.
        """
        if denied.owner:
            self._unknown.append(command(proc))
        elif cause:
            log.info(
                f"The in-use check cannot see the {unseen} of process {proc.pid} "
                f"({command(proc)}). {cause}"
            )

    def log_unknown(self) -> None:
        """One line for all processes whose owner is unknown. Call it after the last `record`: a
        snapshot that InUseUnknown ended has only a part of them.
        """
        if self._unknown:
            log.info(
                f"The in-use check cannot see whose {len(self._unknown)} processes are, and may "
                f"miss what they use: {', '.join(sorted(set(self._unknown)))}"
            )
