"""Types every platform shares."""

import os
from pathlib import Path
from typing import Protocol, Self


class GrantFailed(OSError):
    """The permission fix before a retry failed. Not FileNotFoundError: the entry is still there."""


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
        """An entry's stat. A link is not followed."""
        ...

    def open(self, name: str, seen: os.stat_result) -> "Dir | None":
        """The child directory that `seen` (from lstat) describes.

        Raises FileNotFoundError when the entry vanished. None when another object stands at the
        name: a swapped directory, a link, a file. The child is grantable.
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

    def close(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, *exc: object) -> None: ...
