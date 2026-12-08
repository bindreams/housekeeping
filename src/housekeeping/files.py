"""Read a file that a chore does not own, without changing it."""

import os
import stat
import sys
from pathlib import Path

from housekeeping import log
from housekeeping.platform._macos import set_atime_fd

_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY
_NOATIME = getattr(os, "O_NOATIME", 0)  # Linux only


def _open(path: Path) -> int:
    """O_NOATIME needs file ownership, so a refusal retries without it."""
    if _NOATIME:
        try:
            return os.open(path, _FLAGS | _NOATIME)
        except PermissionError:
            pass
    return os.open(path, _FLAGS)


def read_foreign(path: Path, limit: int) -> str | None:
    """The text of a small regular file, decoded as UTF-8 with bad bytes replaced.

    A missing file gives None and a debug line. Any other failure, a file that is not regular,
    and a file of more than `limit` bytes give None and a warning. A FIFO or a device is never
    read, and at most `limit + 1` bytes are. On macOS, the atime that the read moved is
    restored, also after a failed read.
    """
    try:
        fd = _open(path)
    except FileNotFoundError:
        log.debug(f"{path} is missing")
        return None
    except OSError as error:
        log.warning(f"{path} cannot be read: {error}")
        return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            log.warning(f"{path} is not a regular file, so it is not read")
            return None
        try:
            data = _read(fd, limit + 1)
        finally:
            _restore_atime(path, fd, before)
        if len(data) > limit:
            log.warning(f"{path} is larger than {limit} bytes, so it is not read")
            return None
        return data.decode("utf-8", errors="replace")
    except OSError as error:
        log.warning(f"{path} cannot be read: {error}")
        return None
    finally:
        os.close(fd)


def _read(fd: int, count: int) -> bytes:
    """Read up to `count` bytes, fewer only at the end of the file."""
    chunks = []
    while count > 0:
        chunk = os.read(fd, count)
        if not chunk:
            break
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def _restore_atime(path: Path, fd: int, before: os.stat_result) -> None:
    """Set the atime back through the open fd, so a swapped path cannot redirect it."""
    if sys.platform != "darwin":
        return
    try:
        if os.fstat(fd).st_atime_ns != before.st_atime_ns:
            set_atime_fd(fd, before.st_atime_ns)
    except OSError as error:
        log.warning(f"the atime of {path} cannot be restored: {error}")
