"""The user config file: ${XDG_CONFIG_HOME:-~/.config}/housekeeping/config.yaml."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import expandvars
import humanfriendly
import platformdirs
from ruamel.yaml import YAML
from ruamel.yaml.error import MarkedYAMLError, YAMLError

from housekeeping.platform import escape_literals

_APP = "housekeeping"
_DEFAULT_COUNT = 5
_DEFAULT_SIZE = 10 * 1024 * 1024


class ConfigError(ValueError):
    """The config file or the home directory cannot be used."""


def _xdg(variable: str, fallback: str) -> Path:
    base = os.environ.get(variable)
    if not base or not Path(base).is_absolute():  # the XDG spec: ignore a relative value
        base = str(Path.home() / fallback)
    return Path(base) / _APP


def absolute_from_env(name: str) -> Path | None:
    """The path in the variable, or None when it is not set or empty.

    A ValueError for a relative path: the tool takes it from its own working directory, which a
    chore cannot know.
    """
    value = os.environ.get(name)
    if not value:
        return None
    if not Path(value).is_absolute():
        raise ValueError(f"{name} must be an absolute path, not {value!r}.")
    return Path(value)


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config")


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state")


def cache_dir() -> Path:
    return platformdirs.user_cache_path()


def expand(value: str) -> str:
    """Expand ${VAR} and ${VAR:-default}, then a leading ~."""
    return os.path.expanduser(expandvars.expandvars(escape_literals(value)))


def _expand_at(value: str, where: str) -> str:
    try:
        expanded = expand(value)
    except expandvars.ExpandvarsException as error:
        raise ConfigError(f"'{where}' has the invalid value {value!r}: {error}") from error
    if "\0" in expanded:
        raise ConfigError(
            f"'{where}' has the invalid value {value!r}: it contains a NUL character."
        )
    return expanded


def _expand_deep(value: Any, where: str) -> Any:
    if isinstance(value, str):
        return _expand_at(value, where)
    if isinstance(value, dict):
        return {key: _expand_deep(item, f"{where}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_deep(item, f"{where}[{i}]") for i, item in enumerate(value)]
    return value


def _absolute_path(value: Any, where: str) -> Path:
    path = _expand_at(value, where) if isinstance(value, str) else ""
    if not Path(path).is_absolute():
        raise ConfigError(f"'{where}' must be an absolute path, not {value!r}.")
    return Path(path)


@dataclass(frozen=True)
class Config:
    trash_dirs: tuple[Path, ...]
    log_path: Path | None
    log_count: int
    log_age: float | None  # seconds
    log_size: int | None  # bytes
    _chores: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def chore(self, name: str) -> dict[str, Any]:
        """The expanded chores.<name> section, or {} if absent."""
        where = f"chores.{name}"
        section = self._chores.get(name)
        if section is None:
            return {}
        if not isinstance(section, dict):
            raise ConfigError(f"'{where}' must be a mapping.")
        return _expand_deep(section, where)


def _read(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError as error:
        raise ConfigError(f"{path} is not valid UTF-8: {error.reason}.") from error
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror or error}.") from error
    try:
        data = YAML(typ="safe").load(text)
    except MarkedYAMLError as error:
        mark = error.problem_mark or error.context_mark
        where = f" at line {mark.line + 1}" if mark else ""
        raise ConfigError(f"{path} is not valid YAML{where}: {error.problem}.") from error
    except YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    except RecursionError as error:
        raise ConfigError(f"{path} is not valid YAML: it is nested too deeply.") from error
    except ValueError as error:  # e.g. an integer of more than 4300 digits
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level.")
    return data


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"'{key}' must be a mapping.")
    return value


def _trash_dirs(data: dict[str, Any]) -> tuple[Path, ...]:
    entries = data.get("trash-dirs")
    if entries is None:
        return (state_dir() / "trash",)
    if not isinstance(entries, list):
        raise ConfigError("'trash-dirs' must be a list of paths.")
    return tuple(_absolute_path(entry, f"trash-dirs[{i}]") for i, entry in enumerate(entries))


def _positive(name: str, value: Any, parse, convert) -> Any:
    """A number or a parsable string, greater than zero. None stays None."""
    if value is None:
        return None
    try:
        parsed = value
        if isinstance(value, str):
            try:
                parsed = parse(value)
            except (humanfriendly.InvalidSize, humanfriendly.InvalidTimespan):
                parsed = None
        if isinstance(parsed, bool) or not isinstance(parsed, int | float):
            raise ConfigError(f"'log.rotate.{name}' has the invalid value {value!r}.")
        if isinstance(parsed, float) and not math.isfinite(parsed):
            raise ConfigError(f"'log.rotate.{name}' has the invalid value {value!r}.")
        parsed = convert(parsed)
    except OverflowError as error:
        raise ConfigError(f"'log.rotate.{name}' is too large: {value!r}.") from error
    if parsed <= 0:
        raise ConfigError(f"'log.rotate.{name}' must be greater than zero, not {value!r}.")
    return parsed


def _size(value: Any) -> int | None:
    return _positive("size", value, lambda s: humanfriendly.parse_size(s, binary=True), int)


def _age(value: Any) -> float | None:
    return _positive("age", value, humanfriendly.parse_timespan, float)


def _check_home() -> None:
    """The caches, the state and the trash of a relative home would be below the working directory.

    `expanduser` leaves the `~` when nothing names a home.
    """
    home = os.path.expanduser("~")
    if not Path(home).is_absolute():
        raise ConfigError(f"the home directory must be an absolute path, not {home!r}.")


def load() -> Config:
    """The config of a run. The runner and each chore call it before anything else."""
    _check_home()
    data = _read(config_dir() / "config.yaml")
    log = _section(data, "log")
    rotate = _section(log, "rotate")
    if "path" not in log:
        log_path = state_dir() / "housekeeping.log"
    elif log["path"] is None:
        log_path = None
    else:
        log_path = _absolute_path(log["path"], "log.path")
    count = rotate.get("count", _DEFAULT_COUNT)
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ConfigError(f"'log.rotate.count' must be an integer of zero or more, not {count!r}.")
    return Config(
        trash_dirs=_trash_dirs(data),
        log_path=log_path,
        log_count=count,
        log_age=_age(rotate.get("age")),
        log_size=_size(rotate["size"]) if "size" in rotate else _DEFAULT_SIZE,
        _chores=_section(data, "chores"),
    )
