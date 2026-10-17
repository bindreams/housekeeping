"""Find chores and run a process with a time limit."""

import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path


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


_starting = False  # True while `run` starts a process and has not yet entered its try
_pending: int | None = None  # a termination signal that arrived while `_starting`


def on_termination(signum: int) -> None:
    """For a signal handler: end the runner as the signal would.

    SIGINT raises KeyboardInterrupt, as Ctrl-C does. Any other signal raises SystemExit with the
    conventional code. While `run` starts a process, the handler only records the signal. An exit
    raised inside `Popen`, or before `run` has the process bound, would leave the new process running.
    """
    global _pending
    if _starting:
        _pending = signum
        return
    _end(signum)


def _end(signum: int) -> None:
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


def _exit_if_pending() -> None:
    global _pending
    signum, _pending = _pending, None
    if signum is not None:
        _end(signum)


def run(argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int, timeout: float) -> str:
    """Run the process in its own group. Return "ok", "exit N" or "timed out".

    The time limit is a failure bound on a process that might never exit.
    On expiry, on a termination signal, or on any exception while waiting, the whole group gets
    SIGKILL and is reaped.
    """
    global _starting, _pending
    _starting, _pending = True, None
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=cwd, env=env,
            start_new_session=True,
        )  # fmt: skip
    except OSError as error:
        _starting = False
        _exit_if_pending()
        return f"cannot start ({error})"
    except BaseException:
        _starting, _pending = False, None
        raise
    try:
        _starting = False
        _exit_if_pending()
        code = process.wait(timeout=timeout)
    except BaseException as error:
        # An interrupt or a termination must not leave the chore running after the runner ends.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        if isinstance(error, subprocess.TimeoutExpired):
            return "timed out"
        raise
    return "ok" if code == 0 else f"exit {code}"
