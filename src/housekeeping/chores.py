"""Find chores and run a process with a time limit."""

import logging
import signal
import subprocess
from contextlib import ExitStack
from pathlib import Path

from housekeeping.platform import ChoreProcess, woken_by_signals


def find(directory: Path) -> tuple[list[Path], list[Path]]:
    """Return the chores in name order and the files to skip. Directories are ignored."""
    try:
        entries = sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return [], []
    files = [entry for entry in entries if not entry.is_dir()]
    # A dot file is no chore: an AppleDouble file or an Emacs lock can end in .py.
    found = [f for f in files if f.suffix == ".py" and not f.name.startswith(".")]
    return found, [f for f in files if f not in found]


_held = False  # True while an exit would leave a process of a chore behind
_first: int | None = None  # the first termination signal, which decides the exit


def on_termination(signum: int) -> None:
    """For a signal handler: end the runner as the signal would.

    SIGINT raises KeyboardInterrupt, as Ctrl-C does. Any other signal raises SystemExit with the
    conventional code. While `run` starts, kills or reaps a chore, the handler only records the
    signal, and `run` raises it once that is done. An exit raised in there would leave processes
    running.
    """
    global _held, _first
    if _first is None:
        _first = signum
    if not _held:
        _held = True  # already here, so that a second signal cannot prevent the kill
        _end(_first)


def _end(signum: int) -> None:
    if signum == signal.SIGINT:
        raise KeyboardInterrupt from None  # it can come after the one that it repeats
    raise SystemExit(128 + signum)


def _exit_if_signalled() -> None:
    if _first is not None:
        _end(_first)


def run(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None,
    out: int,
    timeout: float,
    logger: logging.Logger,
) -> str:
    """Run a chore. Return "ok", "exit N", "exit code unknown", "timed out", "cannot start (error)" or
    "cannot wait (error)".

    The time limit is a failure bound on a process that might never exit.
    On expiry, on a termination signal, or on any exception while waiting, the chore is killed with
    its child processes, and reaped. `logger` gets what there is to say about that.
    """
    global _held, _first
    _first = None
    _held = True
    try:
        return _run(argv, env=env, cwd=cwd, out=out, timeout=timeout, logger=logger)
    finally:
        _held = False
        _exit_if_signalled()


def _run(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None,
    out: int,
    timeout: float,
    logger: logging.Logger,
) -> str:
    notes: list[tuple[str, str]] = []
    with ExitStack() as stack:
        stack.callback(_log, logger, notes)
        try:
            signals = stack.enter_context(woken_by_signals())
            process = ChoreProcess.start(
                argv, env=env, cwd=cwd, out=out, signals=signals, notes=notes
            )
        except OSError as error:
            return f"cannot start ({error})"
        try:
            _wait(process, timeout)
        except BaseException as error:
            # An interrupt or a termination must not leave the chore running after the runner ends.
            process.kill_tree()
            if isinstance(error, subprocess.TimeoutExpired):
                return "timed out"
            if isinstance(error, OSError):
                return f"cannot wait ({error})"
            raise
        try:
            code = process.finish()
        except OSError as error:
            notes.append(("error", f"The runner cannot see how the chore ended: {error}"))
            return "exit code unknown"
    return "ok" if code == 0 else f"exit {code}"


def _log(logger: logging.Logger, notes: list[tuple[str, str]]) -> None:
    for level, message in notes:
        getattr(logger, level)(message)


def _wait(process: ChoreProcess, timeout: float) -> None:
    """The only part of `run` that a signal ends at once."""
    global _held
    try:
        _held = False
        _exit_if_signalled()
        process.wait(timeout)
    finally:
        _held = True
