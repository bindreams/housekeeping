"""The nightly runner: housekeeping run [--dry-run] [--chore NAME]."""

import argparse
import logging
import math
import os
import resource
import sys
import time
from pathlib import Path

from housekeeping import chores, mode, pins
from housekeeping.config import Config, ConfigError, cache_dir, config_dir, load, state_dir
from housekeeping.locks import try_lock
from housekeeping.rotate import is_due, rotate
from housekeeping.runner_state import RunnerState
from housekeeping.trash import purge

_DEFAULT_TIMEOUT = 7200.0
_FILE_LIMIT = 10240
_STDERR = 2

Note = tuple[str, str]  # (logger method, message), logged once the log is open


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="housekeeping")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the trash purge and the chores")
    run.add_argument("--dry-run", action="store_true", help="change nothing")
    run.add_argument("--chore", metavar="NAME", help="run only this chore")
    args = parser.parse_args(argv)
    notes = _raise_file_limit()
    try:
        config = load()
    except ConfigError as error:
        for _, message in notes:
            print(f"WARNING: {message}", file=sys.stderr)
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return _run(config, notes, dry=args.dry_run or mode.dry_run(), only=args.chore)


def _raise_file_limit() -> list[Note]:
    """Deep trees in the chores need many open files. Children inherit the limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = min(hard, _FILE_LIMIT)
    if soft >= target:
        return []
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError) as error:
        return [("warning", f"cannot raise the file limit to {target}: {error}")]
    return []


def _timeout() -> tuple[float, str | None]:
    value = os.environ.get("HOUSEKEEPING_CHORE_TIMEOUT")
    if value is None:
        return _DEFAULT_TIMEOUT, None
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        return _DEFAULT_TIMEOUT, f"HOUSEKEEPING_CHORE_TIMEOUT={value!r} is not a positive number"
    return seconds, None


def _run(config: Config, notes: list[Note], *, dry: bool, only: str | None) -> int:
    state = state_dir()
    if not dry:
        state.mkdir(parents=True, exist_ok=True)
        if config.log_path is not None:
            config.log_path.parent.mkdir(parents=True, exist_ok=True)
    with try_lock(state / "run.lock", "flock", create=not dry) as acquired:
        if not acquired:
            print("another run is in progress", file=sys.stderr)
            return 1
        return _locked(config, notes, dry=dry, only=only)


def _locked(config: Config, notes: list[Note], *, dry: bool, only: str | None) -> int:
    state_file = RunnerState.load(state_dir() / "runner.json")
    if state_file.note:
        notes.append(state_file.note)
    log_path = config.log_path
    if log_path is not None and not dry:
        rotation_failed, rotation_notes = _prepare_log(config, log_path, state_file)
        notes += rotation_notes
    else:
        rotation_failed = False
    if dry and log_path is not None and not log_path.exists():
        log_path = None  # a dry run creates no file
    logger, handler = _logger(log_path)
    out = handler.stream.fileno() if isinstance(handler, logging.FileHandler) else _STDERR
    try:
        for level, message in notes:
            getattr(logger, level)(message)
        failed = _work(config, logger, state_file, out, dry=dry, only=only)
    finally:
        handler.close()
    return 1 if failed or rotation_failed else 0


def _logger(path: Path | None) -> tuple[logging.Logger, logging.Handler]:
    handler = (
        logging.FileHandler(path, encoding="utf-8") if path else logging.StreamHandler(sys.stderr)
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
    logger = logging.getLogger("housekeeping.runner")
    logger.handlers = [handler]  # a second call in one process replaces the first handler
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger, handler


def _prepare_log(config: Config, path: Path, state: RunnerState) -> tuple[bool, list[Note]]:
    """Rotate the log when it is due. Record the start time of a new log.

    Return whether the rotation failed, and the notes to log.
    """
    now = time.time()
    notes: list[Note] = []
    failed = False
    exists = path.exists()
    if exists and is_due(path, state.log_started, now, config.log_age, config.log_size):
        error = rotate(path, config.log_count)
        if error is None:
            exists = False
        else:
            failed = True
            notes.append(("error", error))
    if not exists or state.log_started is None:
        state.log_started = now
        state.save()
    return failed, notes


def _work(
    config: Config,
    logger: logging.Logger,
    state_file: RunnerState,
    out: int,
    *,
    dry: bool,
    only: str | None,
) -> bool:
    """Purge, prune, run the chores. Return True when anything failed."""
    failed = False
    if not dry:
        for message in purge(config):
            logger.error(message)
            failed = True
    found, skipped = chores.find(config_dir() / "chores")
    for path in skipped:
        reason = "a hidden file" if path.name.startswith(".") else "not a .py file"
        logger.info(f"skipped {path.name}: it is {reason}")
    private = cache_dir() / "housekeeping" / "uv"
    env = {**os.environ, "UV_CACHE_DIR": str(private)}
    if dry:
        env["HOUSEKEEPING_DRY_RUN"] = "1"
    state = state_dir()
    cwd = state if state.is_dir() else None
    timeout, problem = _timeout()
    if problem:
        logger.warning(f"{problem}, so the limit is {_DEFAULT_TIMEOUT:.0f} s")
    current, pin_warnings = pins.pin_set(found)
    for message in pin_warnings:
        logger.warning(message)
    if current != state_file.pins:
        if dry:
            logger.info("dry run: the private uv cache would be pruned")
        else:
            argv = ["uv", "cache", "prune", "--cache-dir", str(private)]
            status = chores.run(argv, env=env, cwd=cwd, out=out, timeout=timeout)
            if status == "ok":
                state_file.pins = current
                state_file.save()
            else:
                logger.error(f"uv cache prune failed: {status}. The next run tries again.")
                failed = True
    if only is not None:
        found = [path for path in found if path.stem == only]
        if not found:
            logger.error(f"no chore named {only}")
            return True
    for path in found:
        logger.info(f"chore {path.name}: start")
        argv = ["uv", "run", "--script", str(path)]
        status = chores.run(argv, env=env, cwd=cwd, out=out, timeout=timeout)
        logger.info(f"chore {path.name}: {status}")
        failed = failed or status != "ok"
    return failed
