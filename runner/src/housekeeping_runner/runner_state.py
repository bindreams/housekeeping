"""The runner's own state file: <state_dir>/runner.json."""

import json
import logging
from pathlib import Path
from typing import Any

from housekeeping.platform import Note
from housekeeping.state import VERSION, write_json


def _is_time(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


class RunnerState:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.log_started: float | None = None  # when the current log began
        self.pins: list[str] = []  # the rev pins at the last successful prune
        self.note: Note | None = None  # why it loaded as empty

    @classmethod
    def load(cls, path: Path) -> "RunnerState":
        """Read the file. A file that cannot be used loads as empty, with a warning."""
        state = cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state.note = Note(
                logging.INFO, f"runner state file {path} is missing, so it starts empty"
            )
            return state
        except (OSError, ValueError, RecursionError) as error:
            state.note = Note(
                logging.WARNING,
                f"runner state file {path} cannot be read, so it starts empty: {error}",
            )
            return state
        started = data.get("log_started") if isinstance(data, dict) else None
        pins = data.get("pins", []) if isinstance(data, dict) else None
        valid = (
            isinstance(data, dict)
            and data.get("version") == VERSION
            and (started is None or _is_time(started))
            and isinstance(pins, list)
            and all(isinstance(pin, str) for pin in pins)
        )
        if not valid:
            state.note = Note(
                logging.WARNING,
                f"runner state file {path} has an invalid shape, so it starts empty",
            )
            return state
        state.log_started = None if started is None else float(started)
        state.pins = pins
        return state

    def save(self) -> None:
        write_json(
            self.path, {"version": VERSION, "log_started": self.log_started, "pins": self.pins}
        )
