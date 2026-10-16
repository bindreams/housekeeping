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


def run(argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int, timeout: float) -> str:
    """Run the process in its own group. Return "ok", "exit N" or "timed out".

    The time limit is a failure bound on a process that might never exit.
    On expiry the whole group gets SIGKILL.
    """
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=cwd, env=env,
            start_new_session=True,
        )  # fmt: skip
    except OSError as error:
        return f"cannot start ({error})"
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return "timed out"
    return "ok" if code == 0 else f"exit {code}"
