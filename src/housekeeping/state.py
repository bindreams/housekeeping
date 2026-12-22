"""Per-chore state: when each unit was last seen in use. <state_dir>/<chore>.json."""

import errno
import json
import math
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from housekeeping import log, platform
from housekeeping.mode import dry_run
from housekeeping.units import Unit, key

VERSION = 1
_DEFAULT_NAME_MAX = 255


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.extras: dict[str, Any] = {}  # chore-owned data
        self._times: dict[str, float] = {}
        self._seen: set[str] = set()

    @classmethod
    def load(cls, path: Path) -> "State":
        """Read the file. A file that cannot be used loads as empty, with one log line."""
        state = cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return state
        except (OSError, ValueError, RecursionError) as error:
            log.warning(f"state file {path} cannot be read, so it starts empty: {error}")
            return state
        if not isinstance(data, dict) or data.get("version") != VERSION:
            log.warning(f"state file {path} has an unknown version, so it starts empty")
            return state
        units, extras = data.get("units", {}), data.get("extras", {})
        valid = isinstance(units, dict) and isinstance(extras, dict)
        times: dict[str, float] = {}
        for name, value in units.items() if valid else ():
            time = _as_time(value)
            if time is None:
                valid = False
                break
            times[name] = time
        if not valid:
            log.warning(f"state file {path} has an invalid shape, so it starts empty")
            return state
        state._times = times
        state.extras = extras
        return state

    def last_used(self, unit: Unit, now: float | None = None) -> float | None:
        """The stored time. With `now`, a later stored time (a clock error) is cut to `now`."""
        name = key(unit)
        time = self._times.get(name)
        if time is not None and now is not None and time > now:
            time = self._times[name] = now  # record keeps the max, so the cut must be stored
        return time

    def record(self, unit: Unit, t: float) -> None:
        """Keep the newest time. The unit is then seen, so save keeps it."""
        name = key(unit)
        self._times[name] = max(t, self._times.get(name, t))
        self._seen.add(name)

    def save(self) -> None:
        """Write the extras and the units that are seen or whose path is not gone. A dry run writes nothing.

        A night that sees no unit (the tool is busy, or the root is skipped) must not lose the
        history. An unseen unit is dropped when its path (the first path of its key) is gone.
        """
        if dry_run():
            return
        keep = {name for name in self._times if name in self._seen or _exists(name)}
        units = {name: self._times[name] for name in sorted(keep)}
        write_json(self.path, {"version": VERSION, "units": units, "extras": self.extras})


def _exists(name: str) -> bool:
    """True when the key is an absolute path that lstat does not report as gone.

    An opaque key has no path. A key that lstat cannot look up (a NUL, a lone surrogate) names
    no path, and neither does one with a component over NAME_MAX. Any other lstat error (EACCES,
    EIO, ENAMETOOLONG for short components over PATH_MAX) says nothing about the path.
    """
    if not os.path.isabs(name):
        return False
    try:
        platform.lstat(name)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG and _has_long_component(name):
            return False
    return True


def _has_long_component(name: str) -> bool:
    """True when a component is longer in bytes than the NAME_MAX of the nearest existing ancestor.

    The caller has lstat's ENAMETOOLONG for the path. File systems that count characters, not
    bytes, accept a long multibyte name, and lstat reports nothing for it.
    """
    limit = _name_max(os.path.dirname(name))
    return any(len(os.fsencode(part)) > limit for part in name.split("/"))


def _name_max(directory: str) -> int:
    """NAME_MAX of the nearest existing ancestor of `directory`, or 255 when it cannot be read."""
    while True:
        try:
            limit = os.pathconf(directory, "PC_NAME_MAX")
        except OSError:
            parent = os.path.dirname(directory)
            if parent == directory:
                return _DEFAULT_NAME_MAX
            directory = parent
        else:
            return limit if limit > 0 else _DEFAULT_NAME_MAX


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write the JSON file atomically. Create the parent directory."""
    write_atomically(path, json.dumps(data, indent=1).encode())


def write_atomically(path: Path, data: bytes) -> None:
    """Write the file so that its name never leads to a part of the data, even after a power loss.

    Create the parent directory. That the name itself is on the disk needs a sync of the parent.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as temp:
            name = temp.name
            temp.write(data)
            temp.flush()
            platform.sync_file(temp.fileno())
        os.replace(name, path)
    except BaseException:
        if name is not None:
            with suppress(FileNotFoundError):
                os.unlink(name)
        raise


def _as_time(value: Any) -> float | None:
    """The value as a finite float, or None. JSON allows ints too big for a float, and NaN."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None
