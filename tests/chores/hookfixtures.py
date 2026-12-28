"""Fixtures for the prek and pre-commit chore tests: private tool environments and offline hooks."""

import json
import os
import select
import shlex
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from conftest import hold_lock, home_env

HOOKS_YAML = """\
- id: say
  name: say
  entry: echo
  language: system
  pass_filenames: false
"""

FAILURE_BOUND = 300  # seconds; the failure bound on an external child process


def tool_env(tmp_path: Path, home: Path, *, prek_home=None, pre_commit_home=None) -> dict[str, str]:
    """The environment of every prek, pre-commit and git call: all of it below tmp_path."""
    return {
        **home_env(home),
        "PATH": os.environ["PATH"],
        "PREK_HOME": str(prek_home or tmp_path / "prek-home"),
        "PRE_COMMIT_HOME": str(pre_commit_home or tmp_path / "pre-commit-home"),
        "XDG_CACHE_HOME": str(tmp_path / "xdg-cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def run(argv, env, cwd, *, check=True):
    return subprocess.run(
        argv,
        env=env,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
        timeout=300,  # failure bound: a hung tool fails the test
    )


def git(env, cwd, *args):
    return run(["git", *args], env, cwd).stdout.strip()


def make_repo(env, directory: Path) -> Path:
    """A git repository with its identity in the local config."""
    directory.mkdir(parents=True, exist_ok=True)
    git(env, directory, "init", "-q")
    git(env, directory, "config", "user.name", "Test")
    git(env, directory, "config", "user.email", "test@example.com")
    return directory


def make_hook_repo(env, directory: Path) -> str:
    """A local repository that holds one `language: system` hook. Return its revision."""
    make_repo(env, directory)
    (directory / ".pre-commit-hooks.yaml").write_text(HOOKS_YAML)
    git(env, directory, "add", ".")
    git(env, directory, "commit", "-q", "-m", "hooks")
    return git(env, directory, "rev-parse", "HEAD")


def make_project(env, directory: Path, hook_repo: Path, rev: str) -> Path:
    """A project that uses the hook repository. No network is needed."""
    make_repo(env, directory)
    config = f"repos:\n  - repo: {hook_repo}\n    rev: {rev}\n    hooks:\n      - id: say\n"
    (directory / ".pre-commit-config.yaml").write_text(config)
    (directory / "file.txt").write_text("x\n")
    git(env, directory, "add", ".")
    git(env, directory, "commit", "-q", "-m", "init")
    return directory


def make_python_project(env, directory: Path, wheel: Path) -> Path:
    """A project with a local `language: python` hook that installs a local wheel. No network."""
    make_repo(env, directory)
    config = f"""\
repos:
  - repo: local
    hooks:
      - id: say
        name: say
        entry: python -c 'import foo'
        language: python
        additional_dependencies: ["{wheel.as_posix()}"]
        pass_filenames: false
        always_run: true
"""
    (directory / ".pre-commit-config.yaml").write_text(config)
    git(env, directory, "add", ".")
    git(env, directory, "commit", "-q", "-m", "init")
    return directory


def seed_state(home: Path, chore: str, units, at: float) -> None:
    """Write the chore state as if a night had seen each unit in use at `at`."""
    path = home / ".local" / "state" / "housekeeping" / f"{chore}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"version": 1, "units": {str(unit): at for unit in units}, "extras": {}}
    path.write_text(json.dumps(state))


def output_of(child: subprocess.Popen) -> socket.socket:
    """The stdout of `child` as a socket, which ends where the output does.

    A thread copies it, because `select` on Windows takes no pipe.
    """
    ours, theirs = socket.socketpair()

    def copy():
        with child.stdout as pipe, theirs, suppress(ConnectionError):  # the test closed its end
            while chunk := pipe.read1(4096):
                theirs.sendall(chunk)

    # A daemon: a process that the tool leaves behind can hold the pipe open.
    threading.Thread(target=copy, daemon=True).start()
    return ours


@contextmanager
def started(argv, env, cwd):
    """Run the tool. Give it and its output as a socket. A failure in the block kills it."""
    child = subprocess.Popen(
        argv,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    with output_of(child) as out:
        try:
            yield child, out
        except BaseException:
            child.kill()
            child.wait()
            raise


def finish(child: subprocess.Popen, out: socket.socket, output: bytes) -> str:
    """Wait until the tool of `started` ends, which must pass. Return `output` and the rest of it.

    The test fails after FAILURE_BOUND without output or an end.
    """
    out.settimeout(FAILURE_BOUND)
    try:
        while chunk := out.recv(4096):
            output += chunk
        child.wait(timeout=FAILURE_BOUND)
    except (TimeoutError, subprocess.TimeoutExpired):
        raise AssertionError(f"the tool did not end in {FAILURE_BOUND} s: {output!r}") from None
    text = output.decode(errors="replace")
    assert child.returncode == 0, text
    return text


def tool_waits_for_lock(argv, env, cwd, lock: Path, message: str) -> str:
    """Hold `lock`, start the tool, and wait until its output has `message`.

    The tool prints the message only when it waits on the lock. The 60 s bound fails the test
    when the tool prints nothing more. Return the output, after the tool ran to the end
    once the lock was free.
    """
    output = b""
    with ExitStack() as held:
        held.enter_context(hold_lock(lock))
        with started(argv, env, cwd) as (child, out):
            out.settimeout(FAILURE_BOUND)
            while message.encode() not in output:
                try:
                    chunk = out.recv(4096)
                except TimeoutError:
                    raise AssertionError(
                        f"no {message!r} in {FAILURE_BOUND} s: {output!r}"
                    ) from None
                assert chunk, f"the tool ended without {message!r}: {output!r}"
                output += chunk
            held.close()
            return finish(child, out, output)


# The hook connects to the test, and goes on when the test closes the connection.
PAUSE = """\
import os, socket
with socket.create_connection(("127.0.0.1", int(os.environ["PAUSE_PORT"]))) as line:
    line.recv(1)
"""


def make_pausing_project(env, directory: Path) -> Path:
    """A project whose hook runs PAUSE. No network."""
    make_repo(env, directory)
    (directory / "pause.py").write_text(PAUSE)
    entry = json.dumps(f"{shlex.quote(Path(sys.executable).as_posix())} pause.py")
    config = f"""\
repos:
  - repo: local
    hooks:
      - id: pause
        name: pause
        entry: {entry}
        language: system
        pass_filenames: false
        always_run: true
"""
    (directory / ".pre-commit-config.yaml").write_text(config)
    git(env, directory, "add", ".")
    git(env, directory, "commit", "-q", "-m", "init")
    return directory


def hook_started(ready: socket.socket) -> bool:
    """Whether the hook of `paused_in_hook` has connected to `ready`."""
    readable, _, _ = select.select([ready], [], [], 0)
    return bool(readable)


def wait_for_flock_waiter(child: subprocess.Popen, lock: Path, ready: socket.socket) -> None:
    """Wait until `/proc/locks` shows `child` blocked on a flock of `lock`. Linux only.

    Fail when the hook of `paused_in_hook` starts or the child ends first, or after FAILURE_BOUND.
    """
    inode = os.stat(lock).st_ino
    deadline = time.monotonic() + FAILURE_BOUND
    while not blocked_on_flock(child.pid, inode):
        assert not hook_started(ready), "the hook started without waiting on the lock"
        assert child.poll() is None, "the tool ended without waiting on the lock"
        assert time.monotonic() < deadline, f"no wait on the lock in {FAILURE_BOUND} s"
        time.sleep(0.01)


def blocked_on_flock(pid: int, inode: int) -> bool:
    """Whether `/proc/locks` has a waiter line such as `8: -> FLOCK ADVISORY READ <pid>
    00:59:<inode> 0 EOF`.

    The device is left out: `/proc/locks` prints the device of the superblock, which differs
    from `st_dev` on a btrfs subvolume and on some overlayfs setups. The pid pins the waiter.
    """
    with open("/proc/locks") as locks:
        waiters = [line.split() for line in locks if line.split()[1:3] == ["->", "FLOCK"]]
    return any(int(f[5]) == pid and int(f[6].rsplit(":", 1)[1]) == inode for f in waiters)


@contextmanager
def paused_in_hook(argv, env, cwd, *, before_hook=None):
    """Run the tool on a `make_pausing_project` until its hook starts. The block runs while
    the hook waits. Then the hook goes on, and the tool must pass.

    `before_hook(child, ready)` runs once the tool has started, with the socket to which the hook
    will connect, and brings its own bound. The test fails after FAILURE_BOUND of silence from
    the tool.

    On a failure the tool is killed. Its hook ends as well, because every socket is closed.
    """
    output = b""
    with socket.create_server(("127.0.0.1", 0)) as ready:
        env = {**env, "PAUSE_PORT": str(ready.getsockname()[1])}
        with started(argv, env, cwd) as (child, out):
            if before_hook:
                before_hook(child, ready)
            while True:
                readable, _, _ = select.select([ready, out], [], [], FAILURE_BOUND)
                assert readable, f"the hook did not start in {FAILURE_BOUND} s: {output!r}"
                if ready in readable:
                    break
                chunk = out.recv(4096)
                assert chunk, f"the tool ended before its hook started: {output!r}"
                output += chunk
            with ready.accept()[0]:
                yield
            finish(child, out, output)


# Trees -----


def put(root: Path, *parts: str) -> Path:
    path = root.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


def snapshot(*roots: Path, ran: tuple[Path, ...] = ()) -> dict[str, tuple]:
    """Every path below the roots with its mode, size and mtime, and the atime of each file.

    The runner reads its own state file, so that atime is left out. So is the atime of each program
    in `ran`: a monitor such as Sysmon can read a program that ran after it has ended.
    """
    found = {}
    for root in roots:
        for top, dirs, files in os.walk(root, followlinks=False):
            for name in [*dirs, *files]:
                path = os.path.join(top, name)
                info = os.lstat(path)
                moves = "housekeeping" in Path(path).relative_to(root).parts or Path(path) in ran
                atime = None if moves or stat.S_ISDIR(info.st_mode) else info.st_atime_ns
                found[path] = (info.st_mode, info.st_size, info.st_mtime_ns, atime)
    return found


def without(home: Path, found: dict, *names: str) -> dict:
    """Drop the paths that the test setup or the runner own, such as `.config` and `.local`."""
    skip = tuple(str(home / name) for name in names)
    return {
        path: value
        for path, value in found.items()
        if not any(path == top or path.startswith(top + os.sep) for top in skip)
    }


def files_below(root: Path) -> list[Path]:
    return sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())
