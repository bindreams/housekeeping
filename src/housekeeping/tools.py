"""Find and run the command-line tools that a chore uses."""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

from housekeeping import platform

KEY = "executable"


class ToolNotFound(Exception):
    """The tool is not installed, so the chore must delete nothing."""

    key = KEY

    def __init__(self, name: str, override: str | None = None):
        if override:
            message = f"The {KEY} override {override} is not an executable file."
        else:
            message = f"Cannot find {name}. Set the {KEY} key in the chore config section."
        super().__init__(message)
        self.name = name


class ToolFailed(Exception):
    """The tool exited with an error, so the chore must delete nothing from that root."""

    def __init__(self, command: list[str], returncode: int, stderr: str):
        message = f"Command failed with exit code {returncode}: {shlex.join(command)}"
        super().__init__(f"{message}\n{stderr}" if stderr.strip() else message)
        self.command = command
        self.returncode = returncode
        self.stderr = stderr


def tool(name: str, override: str | None = None) -> Path:
    """Return the config override if set, else the tool on PATH."""
    found = shutil.which(override or name)
    if found is None:
        raise ToolNotFound(name, override)
    return Path(found)


def run_tool(exe: Path, *args: str, **kw) -> subprocess.CompletedProcess[str]:
    """Run `exe` with its directory first on PATH. Raise ToolFailed on a non-zero exit."""
    env = dict(os.environ if (given := kw.pop("env", None)) is None else given)
    env["PATH"] = os.pathsep.join([str(exe.parent), *filter(None, [env.get("PATH")])])
    command = [str(exe), *args]
    result = subprocess.run(
        platform.command_line(exe, args),
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        stdin=subprocess.DEVNULL,
        **kw,
    )
    if result.returncode != 0:
        raise ToolFailed(command, result.returncode, result.stderr)
    return result
