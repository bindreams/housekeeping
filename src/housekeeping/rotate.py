"""Rotate the log by hand: .log -> .log.1 -> ... -> .log.<count>."""

import os
from pathlib import Path


def is_due(path: Path, started: float | None, now: float, age: float | None, size: int | None):
    """True when the log is larger than the size limit or older than the age limit."""
    try:
        length = path.stat().st_size
    except FileNotFoundError:
        return False
    if size is not None and length > size:
        return True
    return age is not None and started is not None and now - started > age


def rotate(path: Path, count: int) -> str | None:
    """Rotate the log. With count 0, truncate it. Return an error message, or None."""
    try:
        if count == 0:
            os.truncate(path, 0)
            return None
        for number in range(count - 1, 0, -1):
            older = path.with_name(f"{path.name}.{number}")
            if older.exists():
                os.replace(older, path.with_name(f"{path.name}.{number + 1}"))
        os.replace(path, path.with_name(f"{path.name}.1"))
    except OSError as error:
        return f"log rotation of {path} failed: {error}"
    return None
