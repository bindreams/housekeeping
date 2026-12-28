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
            _remove_above(path, 0)
            return None
        # A name with leading zeros (.log.01) is not .log.1, so it stays.
        shifted = [
            (number, entry)
            for number, entry in _numbered(path)
            if 0 < number < count and entry.name == f"{path.name}.{number}"
        ]
        for number, older in sorted(shifted, reverse=True):
            os.replace(older, path.with_name(f"{path.name}.{number + 1}"))
        os.replace(path, path.with_name(f"{path.name}.1"))
        _remove_above(path, count)
    except OSError as error:
        return f"log rotation of {path} failed: {error}"
    return None


def _numbered(path: Path) -> list[tuple[int, Path]]:
    """List the .log.<n> files in the directory, with their n."""
    prefix = f"{path.name}."
    found = []
    for entry in path.parent.iterdir():
        number = entry.name.removeprefix(prefix)
        if entry.name.startswith(prefix) and number.isascii() and number.isdigit():
            found.append((int(number), entry))
    return found


def _remove_above(path: Path, count: int) -> None:
    """Remove .log.<n> for every n above count. A lowered count leaves such files."""
    for number, entry in _numbered(path):
        if number > count:
            entry.unlink()
