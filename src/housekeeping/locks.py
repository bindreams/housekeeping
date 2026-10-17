"""Non-blocking file locks."""

import errno
import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

_BUSY = (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES)


@contextmanager
def try_lock(path: Path, kind: Literal["flock", "fcntl"], *, create: bool = True) -> Iterator[bool]:
    """Yield False if another process holds the lock, else True. Never waits.

    A missing file yields True with `create=False`. With `create=True` the file is created
    and locked. A parent that is missing or is not a directory yields True: no tool uses
    that cache.
    """
    flags = os.O_RDWR | (os.O_CREAT if create else 0)
    try:
        fd = os.open(path, flags, 0o644)
    except (FileNotFoundError, NotADirectoryError):
        fd = None
    if fd is None:
        yield True
        return
    try:
        try:
            if kind == "flock":
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)
        except OSError as exc:
            if exc.errno not in _BUSY:
                raise
            held = False
        else:
            held = True
        yield held
    finally:
        os.close(fd)
