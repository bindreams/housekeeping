import fcntl
import os
import resource
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from housekeeping import sibling_dirs, units
from housekeeping.config import Config
from housekeeping.trash import purge

_PREFIXES = (
    "XDG_", "UV_", "BAZELISK_", "npm_config_", "NPM_CONFIG_", "HOMEBREW_", "RUSTUP_",
    "CARGO_", "HF_", "DOCKER_", "PRE_COMMIT", "PREK_", "GIT_", "HOUSEKEEPING_", "NODE_", "FNM_",
)  # fmt: skip
_NAMES = ("VIRTUAL_ENV", "CONDA_PREFIX", "RUSTC_BOOTSTRAP")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point HOME at a temp dir and drop every variable that could reach real tools."""
    for name in list(os.environ):
        if name.startswith(_PREFIXES) or name in _NAMES:
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def default_signals():
    """Give SIGINT, SIGHUP and SIGTERM their default action, whatever this process inherited."""
    numbers = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
    defaults = {
        signal.SIGINT: signal.default_int_handler,
        signal.SIGHUP: signal.SIG_DFL,
        signal.SIGTERM: signal.SIG_DFL,
    }
    saved = {number: signal.signal(number, defaults[number]) for number in numbers}
    try:
        yield
    finally:
        for number, previous in saved.items():
            signal.signal(number, previous)


@pytest.fixture(autouse=True)
def fresh_symlink_warnings():
    """Walks and guards report a path once per process. A test is a new run."""
    units._reported.clear()


@contextmanager
def stdin_with(data: bytes):
    """Make fd 0 of this process a pipe that holds `data`, so a child that inherits it can read it."""
    read, write = os.pipe()
    saved = os.dup(0)
    os.write(write, data)
    os.close(write)  # the reader gets the data, then end of file
    os.dup2(read, 0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        os.close(read)
        os.close(saved)


def spy_on_sync(monkeypatch, note):
    """Call note(inode) after each sync that reaches the drive itself.

    Where fcntl has F_FULLFSYNC (macOS), fsync leaves the data in the drive's cache and does not count.
    """
    full = getattr(fcntl, "F_FULLFSYNC", None)
    owner, name = (os, "fsync") if full is None else (fcntl, "fcntl")
    real = getattr(owner, name)

    def spy(fd, *args):
        result = real(fd, *args)
        if full is None or args[:1] == (full,):
            note(os.fstat(fd).st_ino)
        return result

    monkeypatch.setattr(owner, name, spy)


# Siblings that cannot be deleted =====

_STUCK_DEPTH = 100


def stuck_sibling(parent, *targets):
    """A sibling in the recorded directory `parent`, too deep for the purge of `purge_in_vain`.

    At its bottom it holds a symlink to each target.
    """
    sibling_dirs.remember(Path(os.path.realpath(parent)))
    bottom = parent.joinpath(".housekeeping-trash-0123456789abcdef", *["d"] * _STUCK_DEPTH)
    bottom.mkdir(parents=True)
    for index, target in enumerate(targets):
        (bottom / f"link{index}").symlink_to(target)


def siblings_in(parent):
    return sorted(parent.glob(".housekeeping-trash-*"))


def purge_in_vain():
    """A purge that claims every sibling and can delete none. Return its messages.

    The delete holds one open file for each level, so a low limit makes the system refuse it.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    limit = max(int(fd) for fd in os.listdir("/dev/fd")) + 20
    assert limit <= _STUCK_DEPTH
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        return purge(Config(trash_dirs=(), log_path=None, log_count=5, log_age=None, log_size=None))
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


# Chore test helpers =====

CHORES = Path(__file__).resolve().parent.parent / "chores"


def simulate_now(t):
    return {"HOUSEKEEPING_NOW": str(t)}


def stamp(path, at):
    """Set the atime and mtime of path to the absolute time at, without following a symlink."""
    os.utime(path, (at, at), follow_symlinks=False)


def run_chore(name, home, config=None, env=None):
    """Run chores/<name>.py with a fake HOME, an optional config.yaml and only the given variables."""
    home = Path(home)
    if config is not None:
        target = home / ".config" / "housekeeping" / "config.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w") as out:
            YAML().dump(config, out)
    child_env = {"HOME": str(home), "PATH": os.environ["PATH"], **(env or {})}
    return subprocess.run(
        [sys.executable, str(CHORES / f"{name}.py")],
        env=child_env,
        check=False,
        capture_output=True,
        text=True,
        timeout=600,  # failure bound: a hung chore fails the test
    )
