"""Per-chore state: when each unit was last seen in use. <state_dir>/<chore>.json."""

import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from housekeeping import log
from housekeeping.mode import dry_run
from housekeeping.units import Unit, key

VERSION = 1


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
        if not valid or not all(_is_time(time) for time in units.values()):
            log.warning(f"state file {path} has an invalid shape, so it starts empty")
            return state
        state._times = {name: float(time) for name, time in units.items()}
        state.extras = extras
        return state

    def last_used(self, unit: Unit) -> float | None:
        return self._times.get(key(unit))

    def record(self, unit: Unit, t: float) -> None:
        """Keep the newest time. The unit is then seen, so save keeps it."""
        name = key(unit)
        self._times[name] = max(t, self._times.get(name, t))
        self._seen.add(name)

    def save(self) -> None:
        """Write the seen units and the extras. A dry run writes nothing."""
        if dry_run():
            return
        units = {name: self._times[name] for name in sorted(self._seen)}
        write_json(self.path, {"version": VERSION, "units": units, "extras": self.extras})


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Write the JSON file atomically. Create the parent directory."""
    text = json.dumps(data, indent=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
        ) as temp:
            name = temp.name
            temp.write(text)
        os.replace(name, path)
    except BaseException:
        if name is not None:
            with suppress(FileNotFoundError):
                os.unlink(name)
        raise


def _is_time(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
