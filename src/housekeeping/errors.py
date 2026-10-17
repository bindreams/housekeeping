"""The error record of a run: one entry for each failing path."""

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Self

from housekeeping import log


class Failure(str):
    """An error message that remembers the path that failed, so a merge can still see it."""

    path: Path | None

    def __new__(cls, message: str, path: Path | None = None) -> Self:
        failure = super().__new__(cls, message)
        failure.path = path
        return failure


class Errors(list[str]):
    """The errors of a run. The list counts one error for each failing path.

    A second message for a path that already has an error is logged but not counted, so one
    failing path never hides a different failure of itself. The same message for the same path
    is dropped. An error with no path is always counted. `announce` logs each kept message at
    error level, so the record of the context logs what it keeps. A local record, which a caller
    reads to decide something and then merges with `extend`, stays silent.
    """

    def __init__(self, *, announce: bool = False) -> None:
        super().__init__()
        self.announce = announce
        self._messages: dict[Path, set[str]] = {}
        self._kept: list[Failure] = []  # every kept message, counted or not, in order

    def add(self, message: str, path: object = None) -> bool:
        """Record the error. True if it is counted: False if `path` already has an error.

        `path` is an OSError `filename`. A message that `path` already has is not kept at all.
        """
        where = Path(os.fsdecode(path)) if isinstance(path, str | bytes | os.PathLike) else None
        failure = Failure(message, where)
        counted = True
        if where is not None:
            seen = self._messages.setdefault(where, set())
            if message in seen:
                return False
            counted = not seen
            seen.add(message)
        self._kept.append(failure)
        if counted:
            self.append(failure)
        if self.announce:
            log.error(message)
        return counted

    def extend(self, other: Iterable[str]) -> None:
        """Add the errors of another record, with their paths. Plain messages have no path.

        An `Errors` record also hands over the messages it kept but did not count.
        """
        for message in other._kept if isinstance(other, Errors) else other:
            self.add(message, getattr(message, "path", None))
