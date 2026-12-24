"""Read a file that a chore does not own, without changing it."""

import os
import stat
from contextlib import ExitStack
from pathlib import Path

from housekeeping import log
from housekeeping.platform import read_quietly


def read_foreign(path: Path, limit: int) -> str | None:
    """The text of a small regular file, decoded as UTF-8 with bad bytes replaced.

    A missing file gives None and a debug line. Any other failure, a file that is not regular,
    and a file of more than `limit` bytes give None and a warning. A FIFO or a device is never
    read, and at most `limit + 1` bytes are. The atime stays as it was where the platform can
    keep it, also after a failed read.
    """
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(read_quietly(path))
        except FileNotFoundError:
            log.debug(f"{path} is missing")
            return None
        except OSError as error:
            log.warning(f"{path} cannot be read: {error}")
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                log.warning(f"{path} is not a regular file, so it is not read")
                return None
            data = read_up_to(fd, limit + 1)
        except OSError as error:
            log.warning(f"{path} cannot be read: {error}")
            return None
    if len(data) > limit:
        log.warning(f"{path} is larger than {limit} bytes, so it is not read")
        return None
    return data.decode("utf-8", errors="replace")


def read_up_to(fd: int, count: int) -> bytes:
    """Read up to `count` bytes, fewer only at the end of the file."""
    chunks = []
    while count > 0:
        chunk = os.read(fd, count)
        if not chunk:
            break
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)
