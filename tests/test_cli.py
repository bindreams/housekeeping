import json
import logging
import os
import select
import shutil
import signal
import subprocess
import sys
import sysconfig
import textwrap
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import psutil
import pytest
from conftest import (
    ENDING_SIGNALS,
    HOLD,
    HOLD_WITH_A_CHILD,
    HOLD_WITH_A_CHILD_THAT_DENIES,
    WINDOWS,
    hold_lock,
    program,
    unlistable,
    unwritable,
    without_debug_privilege,
)

from housekeeping.config import cache_dir, config_dir, state_dir
from housekeeping.platform import ChoreProcess, Note, try_lock
from housekeeping_runner import cli

if WINDOWS:
    import _winapi

    _TERMINATE, _SYNCHRONIZE = 0x1, 0x100000  # rights on a process
else:
    import resource

    _SETRLIMIT = resource.setrlimit

FAKE_UV = """\
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "cache": os.environ.get("UV_CACHE_DIR")}) + "\\n")
if args[:2] == ["cache", "prune"]:
    sys.exit(int(os.environ.get("FAKE_UV_PRUNE_EXIT", "0")))
if args[:2] == ["run", "--script"]:
    if os.name == "nt":  # execv there starts another process and ends this one at once
        sys.exit(subprocess.call([sys.executable, args[2]]))
    os.execv(sys.executable, [sys.executable, args[2]])
sys.exit(2)
"""


@pytest.fixture(autouse=True)
def restore_file_limit():
    """cli.main raises the soft file limit of the pytest process. Undo that after each test."""
    if WINDOWS:  # it has no such limit
        yield
        return
    saved = resource.getrlimit(resource.RLIMIT_NOFILE)
    yield
    _SETRLIMIT(resource.RLIMIT_NOFILE, saved)  # a test may have patched resource.setrlimit


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake uv on PATH. It logs each call to uv.log and runs scripts with sys.executable."""
    bin_dir = program(tmp_path / "bin" / "uv", FAKE_UV).parent
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.log"))
    return tmp_path


def uv_calls(tmp_path):
    path = tmp_path / "uv.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def chore(name, body="", header=""):
    directory = config_dir() / "chores"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(header + textwrap.dedent(body))


def config(text):
    (config_dir()).mkdir(parents=True, exist_ok=True)
    (config_dir() / "config.yaml").write_text(textwrap.dedent(text))


def pin_header(rev):
    return (
        "# /// script\n"
        '# dependencies = ["housekeeping"]\n'
        "# [tool.uv.sources]\n"
        f'# housekeeping = {{ git = "https://example.invalid/h", rev = "{rev}" }}\n'
        "# ///\n"
    )


def log_text():
    return (state_dir() / "housekeeping.log").read_text()


def append_name(name):
    return f"""
        import os
        with open(os.environ["ORDER"], "a") as f:
            f.write("{name}\\n")
    """


def test_runs_in_name_order(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    for name in ("b", "c", "a"):
        chore(f"{name}.py", append_name(name))
    assert cli.main(["run"]) == 0
    assert (env / "order").read_text().split() == ["a", "b", "c"]


@pytest.mark.parametrize("xdg", [False, True], ids=["default", "xdg"])
def test_a_home_that_is_not_absolute_stops_the_run(env, monkeypatch, capsys, xdg):
    """The runner would put its state, its trash and its uv cache below the working directory."""
    work = env / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("USERPROFILE" if WINDOWS else "HOME", "relative")
    if xdg:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(env / "config"))
        monkeypatch.setenv("XDG_STATE_HOME", str(env / "state"))
        chore("a.py", "print('ran')")
    assert cli.main(["run"]) == 1
    assert "home directory" in capsys.readouterr().err
    assert uv_calls(env) == [] and list(work.iterdir()) == []


def test_failure_does_not_stop_others(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    chore("a.py", "raise SystemExit(3)")
    chore("b.py", append_name("b"))
    assert cli.main(["run"]) == 1
    assert (env / "order").read_text().split() == ["b"]
    assert "exit 3" in log_text()


def test_failed_chore_exit_1(env):
    chore("a.py", "raise SystemExit(1)")
    assert cli.main(["run"]) == 1


@pytest.mark.posix
def test_timeout_kills_group_and_continues(env, monkeypatch):
    monkeypatch.setenv("HOUSEKEEPING_CHORE_TIMEOUT", "3")
    monkeypatch.setenv("ORDER", str(env / "order"))
    fifo = env / "fifo"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    monkeypatch.setenv("FIFO", str(fifo))
    real, limits = ChoreProcess.wait, []

    def wait(self, timeout):
        limits.append(timeout)
        if len(limits) > 1:
            return real(self, timeout)
        ready, _, _ = select.select([reader], [], [], 60)  # failure bound
        assert ready, "the grandchild never became ready"
        assert os.read(reader, 100) == b"x"
        return real(self, 0)  # the limit passes now that the grandchild runs

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    chore(
        "a.py",
        """
        import os, signal, subprocess, sys
        fd = os.open(os.environ["FIFO"], os.O_WRONLY)
        code = "import os, signal; os.write(1, b'x'); signal.pause()"
        subprocess.Popen([sys.executable, "-c", code], stdout=fd)
        signal.pause()
        """,
    )
    chore("b.py", append_name("b"))
    try:
        assert cli.main(["run"]) == 1
        while True:  # EOF arrives when no process holds the write end. 60 s is the failure bound.
            ready, _, _ = select.select([reader], [], [], 60)
            assert ready, "a descendant of the chore survived"
            try:
                chunk = os.read(reader, 100)
            except BlockingIOError:
                continue
            assert chunk == b""
            break
    finally:
        os.close(reader)
    assert limits == [3.0, 3.0]
    assert (env / "order").read_text().split() == ["b"]
    assert "chore a.py: timed out" in log_text()


@pytest.mark.posix
def test_a_chore_that_cannot_be_killed_is_in_the_log_and_the_next_one_runs(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    monkeypatch.setenv("GO", str(env / "go"))
    os.mkfifo(env / "go")
    release = os.open(env / "go", os.O_RDWR)
    wait, chores_run = ChoreProcess.wait, []

    def first_is_late(self, timeout):
        chores_run.append(self._process)
        return wait(self, 0 if len(chores_run) == 1 else timeout)

    def refuse(self):
        raise PermissionError(1, "the chore is another user's")

    monkeypatch.setattr(ChoreProcess, "wait", first_is_late)
    monkeypatch.setattr(ChoreProcess, "_kill_group", refuse)
    chore("a.py", "import os\nos.read(os.open(os.environ['GO'], os.O_RDWR), 1)\n")
    chore("b.py", append_name("b"))
    try:
        assert cli.main(["run"]) == 1
        assert (env / "order").read_text().split() == ["b"]
        [error] = [line for line in log_text().splitlines() if " ERROR: " in line]
        assert "may still run" in error and "another user's" in error
        assert "chore a.py: timed out" in log_text() and "chore b.py: ok" in log_text()
    finally:
        os.write(release, b"x")
        chores_run[0].wait()
        os.close(release)


@pytest.mark.posix
def test_escaped_descendant_does_not_block_runner(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    monkeypatch.setenv("PIDFILE", str(env / "pid"))
    chore(
        "a.py",
        """
        import os, subprocess, sys
        child = subprocess.Popen(
            [sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True
        )
        with open(os.environ["PIDFILE"] + ".tmp", "w") as f:
            f.write(str(child.pid))
        os.replace(os.environ["PIDFILE"] + ".tmp", os.environ["PIDFILE"])
        """,
    )
    chore("b.py", append_name("b"))
    code = "import sys; from housekeeping_runner import cli; sys.exit(cli.main(['run']))"
    runner = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    exited = False
    try:
        # 60 s is the failure bound: a runner that waits for the descendant never exits.
        status = runner.wait(timeout=60)
        exited = True
        assert status == 0
        assert (env / "order").read_text().split() == ["b"]
    finally:
        if not exited:  # after the exit the group id may belong to another group
            # A stuck runner. The chores have their own session.
            with suppress(ProcessLookupError):
                os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()
        with suppress(OSError, ProcessLookupError):  # the file is absent or complete
            os.kill(int((env / "pid").read_text()), signal.SIGKILL)


# The runner states the signal dispositions that it starts with, so the test does not depend on
# what the test process inherited (an ignored SIGINT, for example).
_SET_SIGNALS = (
    "import signal, sys\n"
    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
    "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
)
_RUN = "from housekeeping_runner import cli\nsys.exit(cli.main(['run']))\n"
RUNNER = _SET_SIGNALS + _RUN
BLOCKING_CHORE = """
import os, signal, subprocess, sys
subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
os.write(1, b"READY %d\\n" % os.getpid())
signal.pause()
"""


@pytest.mark.posix
@pytest.mark.parametrize(
    ("sent", "code"),
    [("SIGTERM", 143), ("SIGHUP", 129), ("SIGINT", -signal.SIGINT)],
)
def test_termination_ends_the_runner_and_the_chore_group_and_frees_the_lock(env, sent, code):
    config("log:\n  path: null\n")
    chore("a.py", BLOCKING_CHORE)
    reader, writer = os.pipe()
    # The chore and its child inherit the runner's stderr: EOF means every group member is gone.
    runner = subprocess.Popen([sys.executable, "-c", RUNNER], stderr=writer, start_new_session=True)
    os.close(writer)
    chore_group = None
    exited = gone = False
    try:
        seen = b""
        while b"READY " not in seen or not seen.endswith(b"\n"):
            chunk = os.read(reader, 4096)
            assert chunk, "the runner or the chore ended before the chore was ready"
            seen += chunk
        chore_group = int(seen.split(b"READY ")[1].split()[0])
        runner.send_signal(signal.Signals[sent])
        status = runner.wait(timeout=60)  # 60 s is the failure bound on the exit
        exited = True
        assert status == code
        while os.read(reader, 4096):  # EOF: no member of the chore's group survives
            pass
        gone = True
        with try_lock(state_dir() / "run.lock", create=False) as free:
            assert free
    finally:
        # After a proof, the group id may belong to another group.
        if chore_group is not None and not gone:
            with suppress(ProcessLookupError):
                os.killpg(chore_group, signal.SIGKILL)
        if not exited:
            with suppress(ProcessLookupError):
                os.killpg(runner.pid, signal.SIGKILL)
        runner.wait()
        os.close(reader)


HOLDING_CHORE = """
import os, signal
from housekeeping.config import state_dir
from housekeeping.platform import ChoreProcess, try_lock
from housekeeping.reap import Context

if os.environ.get("HOLD"):
    with try_lock(state_dir() / "a.lock") as held:
        assert held
        os.write(1, b"READY %d\\n" % os.getpid())
        signal.pause()
else:
    Context.start("a")  # exits 0 while another copy holds the chore lock
    open(os.environ["MARK"], "w").close()  # reached only with the lock: a run would delete here
"""


def _read_until_newline(reader, marker):
    seen = b""
    while marker not in seen or not seen.endswith(b"\n"):
        chunk = os.read(reader, 4096)
        assert chunk, "the runner or the chore ended before it was ready"
        seen += chunk
    return seen


@pytest.mark.posix
def test_chore_outliving_a_killed_runner_keeps_its_lock_and_stops_the_next_copy(env, monkeypatch):
    """SIGKILL cannot be caught, so the chore lock alone keeps two copies off the cache."""
    config("log:\n  path: null\n")
    chore("a.py", HOLDING_CHORE)
    monkeypatch.setenv("MARK", str(env / "mark"))
    first_out, first_in = os.pipe()
    second_out, second_in = os.pipe()
    first = second = None
    chore_pid = None
    try:
        monkeypatch.setenv("HOLD", "1")
        first = subprocess.Popen(
            [sys.executable, "-c", RUNNER], stderr=first_in, start_new_session=True
        )
        os.close(first_in)
        first_in = -1
        seen = _read_until_newline(first_out, b"READY ")
        chore_pid = int(seen.split(b"READY ")[1].split()[0])
        first.send_signal(signal.SIGKILL)  # the runner only: the chore has its own session
        assert first.wait() == -signal.SIGKILL
        monkeypatch.delenv("HOLD")
        second = subprocess.Popen(
            [sys.executable, "-c", RUNNER], stderr=second_in, start_new_session=True
        )
        os.close(second_in)
        second_in = -1
        assert second.wait(timeout=60) == 0  # 60 s is the failure bound on the exit
        output = b""
        while chunk := os.read(second_out, 4096):  # EOF: the second chore has exited
            output += chunk
        assert b"a: another run holds the lock, so this run stops" in output
        assert not (env / "mark").exists()  # the second copy stopped before it did any work
        os.kill(chore_pid, 0)  # the first chore is still alive
    finally:
        if chore_pid is not None:
            with suppress(ProcessLookupError):
                os.kill(chore_pid, signal.SIGKILL)  # the first chore is ours; init reaps it
            with suppress(OSError):
                while os.read(first_out, 4096):  # EOF: no process holds the pipe any more
                    pass
        for runner in (first, second):
            if runner is not None:
                if runner.poll() is None:
                    runner.kill()
                runner.wait()
        for fd in (first_out, first_in, second_out, second_in):
            if fd != -1:
                os.close(fd)


SLOW_CHORE = """
import os
fd = os.open(os.environ["GO"], os.O_RDWR)  # O_RDWR does not block, and no read sees EOF
os.write(1, b"READY %d\\n" % os.getpid())
os.read(fd, 1)  # blocks until the test writes a byte
"""


@pytest.mark.posix
@pytest.mark.parametrize("ignored", ["SIGHUP", "SIGTERM"])
def test_runner_started_with_a_signal_ignored_survives_it(env, monkeypatch, ignored):
    """As under nohup: an ignored SIGHUP or SIGTERM stays ignored while a chore runs."""
    config("log:\n  path: null\n")
    go = env / "go"
    os.mkfifo(go)
    monkeypatch.setenv("GO", str(go))
    chore("a.py", SLOW_CHORE)
    code = _SET_SIGNALS + f"signal.signal(signal.{ignored}, signal.SIG_IGN)\n" + _RUN
    reader, writer = os.pipe()
    runner = subprocess.Popen([sys.executable, "-c", code], stderr=writer, start_new_session=True)
    os.close(writer)
    chore_pid = None
    exited = False
    try:
        seen = _read_until_newline(reader, b"READY ")
        chore_pid = int(seen.split(b"READY ")[1].split()[0])
        runner.send_signal(signal.Signals[ignored])
        with open(go, "wb") as release:  # the chore reads one byte and ends
            release.write(b"x")
        status = runner.wait(timeout=60)  # 60 s is the failure bound on the exit
        exited = True
        assert status == 0
    finally:
        if not exited:
            if chore_pid is not None:  # the chore has its own session
                with suppress(ProcessLookupError):
                    os.kill(chore_pid, signal.SIGKILL)
            runner.kill()
            runner.wait()
        os.close(reader)


# The runner on Windows =====

_WINDOWS_START = """
import ctypes, os, signal, subprocess, sys
from housekeeping_runner import cli
# A process can inherit that it ignores Ctrl-C, for example from sshd.
ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGBREAK, signal.SIG_DFL)
"""
_WINDOWS_RUN = "sys.exit(cli.main(['run']))\n"
_SEND = """
import ctypes, os, sys
kernel32, user32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
kernel32.GetConsoleWindow.restype = ctypes.c_void_p
user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_size_t]
kernel32.FreeConsole()
assert kernel32.AttachConsole(int(sys.argv[1]))
ignore = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(lambda event: 1)
kernel32.SetConsoleCtrlHandler(ignore, True)  # the event comes here too
if sys.argv[2] == "close":
    wm_close, window = 0x10, kernel32.GetConsoleWindow()
    kernel32.FreeConsole()  # Windows ends every process of a console that closes
    assert user32.PostMessageW(window, wm_close, 0, 0)
else:
    assert kernel32.GenerateConsoleCtrlEvent(["ctrl-c", "ctrl-break"].index(sys.argv[2]), 0)
os._exit(0)  # the event can call `ignore` at any time, so Python must not be taken down before
"""


def windows_runner(code):
    return in_a_console(sys.executable, "-c", code)


@contextmanager
def in_a_console(*argv):
    """Run the program in a hidden console of its own, which no other program shares."""
    startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW)  # 0: hidden
    runner = subprocess.Popen(
        argv,
        creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )  # fmt: skip
    try:
        yield runner
    finally:
        runner.kill()
        runner.communicate()


def send(event, runner):
    subprocess.run(
        [sys.executable, "-c", _SEND, str(runner.pid), event],
        check=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )  # fmt: skip


@pytest.mark.windows
def test_runner_runs_a_chore_on_windows(env):
    chore("x.py", "print('from the chore')")
    chore("y.py", "raise SystemExit(1)")
    installed = Path(sys.executable).with_name("housekeeping.exe")
    assert subprocess.run([installed, "run", "--chore", "x"], check=False).returncode == 0
    assert "from the chore" in log_text()
    assert "chore x.py: ok" in log_text()


@pytest.mark.windows
def test_timeout_kills_grandchild(env, monkeypatch, waiting):
    monkeypatch.setenv("HOUSEKEEPING_CHORE_TIMEOUT", "3")
    monkeypatch.setenv("ORDER", str(env / "order"))
    real, tree, limits = ChoreProcess.wait, [], []

    def wait(self, timeout):
        limits.append(timeout)
        if len(limits) > 1:
            return real(self, timeout)
        tree.extend([waiting(), waiting()])
        return real(self, 0)  # the limit passes now that the grandchild runs

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    chore("a.py", HOLD_WITH_A_CHILD)
    chore("b.py", append_name("b"))
    assert cli.main(["run"]) == 1
    assert limits == [3.0, 3.0]
    assert "chore a.py: timed out" in log_text()
    assert (env / "order").read_text().split() == ["b"]
    assert [process.has_ended() for process in tree] == [True, True]


@pytest.mark.windows
def test_the_log_names_a_process_that_the_runner_could_not_await(env, monkeypatch, waiting):
    real, tree = ChoreProcess.wait, []

    def wait(self, timeout):
        tree.extend([waiting(), waiting()])
        stack.enter_context(without_debug_privilege())
        return real(self, 0)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    chore("a.py", HOLD_WITH_A_CHILD_THAT_DENIES)
    with ExitStack() as stack:
        assert cli.main(["run"]) == 1
    [line] = [line for line in log_text().splitlines() if "WARNING" in line]
    assert line.endswith(f": python.exe ({tree[0].pid})")


_NO_CONSOLE = "ctypes.WinDLL('kernel32').FreeConsole()\n"


@pytest.mark.windows
@pytest.mark.parametrize("has_console", [True, False])
def test_a_chore_writes_to_the_log_and_gets_no_window_of_its_own(env, has_console):
    """The window that it sees with a console is the hidden one of the runner."""
    chore(
        "a.py",
        """
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32")
        print("window:", kernel32.GetConsoleWindow() != 0)
        print("console:", kernel32.GetConsoleCP() != 0)
        """,
    )
    start = _WINDOWS_START if has_console else _WINDOWS_START + _NO_CONSOLE
    with windows_runner(start + _WINDOWS_RUN) as runner:
        assert runner.wait(timeout=60) == 0
    assert f"window: {has_console}\nconsole: True\n" in log_text()


@pytest.mark.windows
def test_a_chore_can_write_to_the_console_of_the_runner(env):
    config("log:\n  path: null\n")
    chore("a.py", "print('from the chore')")
    stderr = "os.dup2(os.open('CONOUT$', os.O_RDWR), 2)\n"
    with windows_runner(_WINDOWS_START + stderr + _WINDOWS_RUN) as runner:
        assert runner.wait(timeout=60) == 0


@pytest.mark.windows
@pytest.mark.parametrize(
    ("event", "code"), [("ctrl-c", 0xC000013A), ("ctrl-break", 149), ("close", 0xC000013A)]
)
def test_a_console_event_ends_the_runner_and_the_chore_and_frees_the_lock(
    env, waiting, event, code
):
    chore("a.py", HOLD_WITH_A_CHILD)
    with windows_runner(_WINDOWS_START + _WINDOWS_RUN) as runner:
        tree = [waiting(), waiting()]
        send(event, runner)
        assert runner.wait(timeout=60) == code  # 60 s is the failure bound on the exit
        with try_lock(state_dir() / "run.lock", create=False) as free:
            assert free
        assert all(process.has_ended(within=60) for process in tree)


@pytest.mark.windows
def test_a_killed_runner_leaves_no_chore_behind(env, waiting):
    chore("a.py", HOLD_WITH_A_CHILD)
    note = "print(os.getpid(), flush=True)\n"
    with windows_runner(_WINDOWS_START + note + _WINDOWS_RUN) as runner:
        tree = [waiting(), waiting()]
        # Not runner.kill(): in a venv that ends the launcher of the runner.
        os.kill(int(runner.stdout.readline()), signal.SIGTERM)
        runner.wait(timeout=60)
        assert all(process.has_ended(within=60) for process in tree)
        with try_lock(state_dir() / "run.lock", create=False) as free:
            assert free


@pytest.fixture(scope="module")  # so it is made before a test isolates the environment
def installed(tmp_path_factory):
    """housekeeping.exe as uv installs it: a launcher that starts Python.

    The packages that it needs are those of this environment. The install needs the network only
    when this uv is too new or too old for the build backend in pyproject.toml.
    """
    directory = tmp_path_factory.mktemp("installed")
    uv, venv, project = shutil.which("uv"), directory / "venv", Path(__file__).parent.parent
    python = venv / "Scripts" / "python.exe"
    env = os.environ | {"UV_CACHE_DIR": str(directory / "uv")}
    for command in (
        [uv, "venv", "--offline", "--python", sys.executable, venv],
        [uv, "pip", "install", "--no-deps", "--python", python, project, project / "runner"],
    ):
        subprocess.run(command, check=True, env=env)
    others = sysconfig.get_path("purelib")
    (venv / "Lib" / "site-packages" / "others.pth").write_text(others, encoding="utf-8")
    return python.with_name("housekeeping.exe")


@pytest.mark.windows
@pytest.mark.uv
@pytest.mark.network  # for `installed`
def test_the_end_of_the_installed_launcher_ends_the_runner_the_chore_and_its_child(
    installed, env, waiting
):
    chore("a.py", HOLD_WITH_A_CHILD)
    with in_a_console(installed, "run") as launcher:
        tree = [waiting(), waiting()]
        started = psutil.Process(launcher.pid).children(recursive=True)
        assert {process.pid for process in tree} < {process.pid for process in started}
        with try_lock(state_dir() / "run.lock", create=False) as free:
            assert not free
        launcher.kill()
        _, alive = psutil.wait_procs(started, timeout=60)  # 60 s is the failure bound
        assert alive == [] and all(process.has_ended() for process in tree)
        with try_lock(state_dir() / "run.lock", create=False) as free:
            assert free


_KILLED_IN_START = """
real = subprocess.Popen
def killed(*args, **kwargs):
    process = real(*args, **kwargs)
    print(process.pid, flush=True)
    sys.stdin.read()
    os.kill(os.getpid(), signal.SIGTERM)
subprocess.Popen = killed
"""


@pytest.mark.windows
def test_a_runner_killed_while_it_starts_a_chore_leaves_no_process(env):
    """The chore exists then, and has not run yet."""
    chore("a.py", "")
    with windows_runner(_WINDOWS_START + _KILLED_IN_START + _WINDOWS_RUN) as runner:
        chore_pid = int(runner.stdout.readline())
        chore_process = _winapi.OpenProcess(_SYNCHRONIZE | _TERMINATE, False, chore_pid)
        runner.stdin.close()  # the runner goes on, and is killed
        assert runner.wait(timeout=60) == signal.SIGTERM
        try:
            ended = _winapi.WaitForSingleObject(chore_process, 60_000)  # the failure bound
            assert ended == _winapi.WAIT_OBJECT_0
        finally:
            with suppress(PermissionError):  # it has ended
                _winapi.TerminateProcess(chore_process, 1)
            _winapi.CloseHandle(chore_process)


@pytest.mark.windows
def test_ctrl_c_that_the_runner_ignores_does_not_end_the_chore(env, waiting):
    chore("a.py", HOLD)
    ignore = "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
    with windows_runner(_WINDOWS_START + ignore + _WINDOWS_RUN) as runner:
        process = waiting()
        send("ctrl-c", runner)
        process.release()
        assert runner.wait(timeout=60) == 0
    assert "chore a.py: ok" in log_text()


@pytest.mark.usefixtures("default_signals")
def test_run_leaves_the_signal_handlers_as_it_found_them(env):
    before = [signal.getsignal(number) for number in ENDING_SIGNALS]
    assert cli.main(["run"]) == 0
    assert [signal.getsignal(number) for number in ENDING_SIGNALS] == before


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("ignored", ENDING_SIGNALS)
def test_an_ignored_termination_signal_stays_ignored_in_the_termination_window(ignored):
    """A runner started with a signal ignored (a background job, nohup) keeps ignoring it."""
    others = set(ENDING_SIGNALS) - {ignored}
    signal.signal(ignored, signal.SIG_IGN)  # the fixture restores it
    with cli._exit_on_termination():
        assert signal.getsignal(ignored) == signal.SIG_IGN
        for other in others:  # the signals that were not ignored are still handled
            assert signal.getsignal(other) not in (signal.SIG_DFL, signal.default_int_handler)
    assert signal.getsignal(ignored) == signal.SIG_IGN
    assert all(
        signal.getsignal(other) in (signal.SIG_DFL, signal.default_int_handler) for other in others
    )


def test_busy_run_lock_exits_1(env, capfd):
    state_dir().mkdir(parents=True)
    with hold_lock(state_dir() / "run.lock"):
        assert cli.main(["run"]) == 1
    assert "another run is in progress" in capfd.readouterr().err


def test_busy_run_lock_leaves_log_unchanged(env):
    state_dir().mkdir(parents=True)
    (state_dir() / "housekeeping.log").write_text("old\n")
    with hold_lock(state_dir() / "run.lock"):
        cli.main(["run"])
    assert log_text() == "old\n"
    assert not (state_dir() / "runner.json").exists()


def test_first_run_creates_state_and_log_dirs(env):
    log_path = env / "logs" / "deep" / "h.log"
    config(f"log:\n  path: {log_path}\n")
    assert cli.main(["run"]) == 0
    assert state_dir().is_dir()
    assert log_path.is_file()


def test_trash_purged_at_start(env):
    entry = state_dir() / "trash" / ".housekeeping-trash" / "0123456789abcdef"
    entry.mkdir(parents=True)
    (entry / "file").write_text("x")
    assert cli.main(["run"]) == 0
    assert not entry.exists()


def test_purge_errors_exit_1(env, monkeypatch):
    monkeypatch.setattr(cli, "purge", lambda config: ["boom"])
    assert cli.main(["run"]) == 1
    assert "ERROR" in log_text()
    assert "boom" in log_text()


def test_dry_run_env(env, monkeypatch):
    monkeypatch.setenv("OUT", str(env / "out"))
    chore(
        "a.py",
        'import os\nopen(os.environ["OUT"], "w").write(os.environ.get("HOUSEKEEPING_DRY_RUN", "-"))\n',
    )
    assert cli.main(["run", "--dry-run"]) == 0
    assert (env / "out").read_text() == "1"
    assert cli.main(["run"]) == 0
    assert (env / "out").read_text() == "-"


def test_dry_run_changes_no_runner_state(env):
    entry = state_dir() / "trash" / ".housekeeping-trash" / "0123456789abcdef"
    entry.mkdir(parents=True)
    log = state_dir() / "housekeeping.log"
    log.write_text("x" * 100)
    config("log:\n  rotate:\n    size: 10\n")
    chore("a.py", header=pin_header("aaa"))
    assert cli.main(["run", "--dry-run"]) == 0
    assert entry.is_dir()
    assert not (state_dir() / "runner.json").exists()
    assert not (state_dir() / "housekeeping.log.1").exists()
    assert log.read_text().startswith("x" * 100)
    assert all(call["args"][0] != "cache" for call in uv_calls(env))


def test_dry_run_creates_nothing(env, capfd):
    chore("a.py", "print('hi')")
    assert cli.main(["run", "--dry-run"]) == 0
    assert not state_dir().exists()
    assert "hi" in capfd.readouterr().err


def test_non_py_files_skipped_and_logged(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    chore("a.py", append_name("a"))
    chore("notes.txt", "x")
    chore("README.md", "x")
    assert cli.main(["run"]) == 0
    assert (env / "order").read_text().split() == ["a"]
    assert "skipped notes.txt: it is not a .py file" in log_text()
    assert "skipped README.md: it is not a .py file" in log_text()


def test_chore_cwd_and_stdin(env):
    chore(
        "a.py",
        """
        import json, os, sys
        info = {"cwd": os.getcwd(), "stdin": sys.stdin.read()}
        json.dump(info, open("out.json", "w"))
        """,
    )
    assert cli.main(["run"]) == 0
    info = json.loads((state_dir() / "out.json").read_text())
    assert os.path.realpath(info["cwd"]) == os.path.realpath(state_dir())
    assert info["stdin"] == ""


@pytest.mark.posix
def test_chore_leads_its_process_group(env):
    chore("a.py", "import os\nopen('out', 'w').write(str(os.getpgid(0) == os.getpid()))\n")
    assert cli.main(["run"]) == 0
    assert (state_dir() / "out").read_text() == "True"


def test_chore_output_lands_in_frame(env):
    chore(
        "a.py",
        """
        import sys
        print("OUT-LINE", flush=True)
        print("ERR-LINE", file=sys.stderr, flush=True)
        """,
    )
    assert cli.main(["run"]) == 0
    text = log_text()
    order = [text.index(s) for s in ("chore a.py: start", "OUT-LINE", "ERR-LINE", "chore a.py: ok")]
    assert order == sorted(order)


def test_chore_output_has_the_encoding_of_the_log(env, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1251")  # as the encoding of a system can be
    chore("a.py", "print('\\u0436')")
    assert cli.main(["run"]) == 0
    assert "\u0436" in (state_dir() / "housekeeping.log").read_text(encoding="utf-8")


def test_a_chore_can_print_a_name_that_is_no_valid_text(env):
    """What os.fsdecode gives for b"caf\\xe9" on POSIX, and half of a pair on Windows."""
    chore("a.py", "print('caf\\udce9')\nprint('after')\n")
    assert cli.main(["run"]) == 0
    assert "caf\\udce9\nafter\n" in log_text()


def test_log_path_null_goes_to_stderr(env, capfd):
    config("log:\n  path: null\n")
    chore("a.py", "import sys\nprint('ERR-LINE', file=sys.stderr)\n")
    assert cli.main(["run"]) == 0
    err = capfd.readouterr().err
    assert "ERR-LINE" in err
    assert "chore a.py: ok" in err
    assert not (state_dir() / "housekeeping.log").exists()


def test_log_rotation_by_size_age_and_count(env):
    log = state_dir() / "housekeeping.log"
    state_dir().mkdir(parents=True)

    def old(name, text):
        (state_dir() / name).write_text(text)

    config("log:\n  rotate:\n    count: 2\n    size: 10\n")
    old("housekeeping.log", "first" * 5)
    old("housekeeping.log.1", "one")
    old("housekeeping.log.2", "two")
    assert cli.main(["run"]) == 0
    assert (state_dir() / "housekeeping.log.1").read_text() == "first" * 5
    assert (state_dir() / "housekeeping.log.2").read_text() == "one"
    assert not (state_dir() / "housekeeping.log.3").exists()
    assert "first" not in log.read_text()
    # By age: the start time in runner.json is old, and the file is small.
    config("log:\n  rotate:\n    count: 2\n    age: 1h\n    size: 1GB\n")
    log.write_text("small")
    injected = time.time() - 7200
    (state_dir() / "runner.json").write_text(
        json.dumps({"version": 1, "log_started": injected, "pins": []})
    )
    assert cli.main(["run"]) == 0
    assert (state_dir() / "housekeeping.log.1").read_text() == "small"
    # A run without a limit hit keeps the log and the start time.
    config("log:\n  rotate:\n    count: 2\n    age: 1000d\n    size: 1GB\n")
    before = json.loads((state_dir() / "runner.json").read_text())["log_started"]
    assert before > injected  # the age rotation reset the start time
    kept = log.read_text()
    assert cli.main(["run"]) == 0
    assert log.read_text().startswith(kept)
    assert json.loads((state_dir() / "runner.json").read_text())["log_started"] == before


def test_log_count_zero_truncates(env):
    state_dir().mkdir(parents=True)
    (state_dir() / "housekeeping.log").write_text("STALE" * 10)
    config("log:\n  rotate:\n    count: 0\n    size: 10\n")
    assert cli.main(["run"]) == 0
    assert "STALE" not in log_text()
    assert not (state_dir() / "housekeeping.log.1").exists()


def test_missing_runner_json_logs_one_line(env):
    assert cli.main(["run"]) == 0
    assert log_text().count("runner state file") == 1


def test_malformed_runner_json_loads_empty_with_one_log_line(env):
    state_dir().mkdir(parents=True)
    (state_dir() / "runner.json").write_text("{")
    assert cli.main(["run"]) == 0
    assert log_text().count("runner state file") == 1


def test_deeply_nested_runner_json_loads_empty_with_one_log_line(env):
    state_dir().mkdir(parents=True)
    (state_dir() / "runner.json").write_text("[" * 200000)
    assert cli.main(["run"]) == 0
    assert log_text().count("runner state file") == 1


def test_failed_rotation_logs_error_exit_1_and_continues(env):
    state_dir().mkdir(parents=True)
    log = state_dir() / "housekeeping.log"
    log.write_text("x" * 100)
    (state_dir() / "housekeeping.log.1").mkdir()
    config("log:\n  rotate:\n    count: 1\n    size: 10\n")
    chore("a.py", "")
    assert cli.main(["run"]) == 1
    assert "ERROR: log rotation" in log_text()
    assert "chore a.py: ok" in log_text()
    assert log_text().startswith("x" * 100)


def test_private_cache_pruned_before_chores_only_when_pins_change(env):
    private = str(cache_dir() / "housekeeping" / "uv")
    chore("a.py", header=pin_header("aaa"))

    def runs():
        before = len(uv_calls(env))
        assert cli.main(["run"]) == 0
        return [call["args"][:2] for call in uv_calls(env)[before:]]

    assert runs() == [["cache", "prune"], ["run", "--script"]]
    assert uv_calls(env)[0]["args"] == ["cache", "prune", "--cache-dir", private]
    assert runs() == [["run", "--script"]]
    chore("a.py", header=pin_header("bbb"))
    assert runs() == [["cache", "prune"], ["run", "--script"]]
    assert all(call["cache"] == private for call in uv_calls(env) if call["args"][0] == "run")
    assert json.loads((state_dir() / "runner.json").read_text())["pins"] == ["bbb"]


def test_failed_prune_keeps_old_pin_set(env, monkeypatch):
    chore("a.py", header=pin_header("aaa"))
    assert cli.main(["run"]) == 0
    chore("a.py", header=pin_header("bbb"))
    monkeypatch.setenv("FAKE_UV_PRUNE_EXIT", "1")
    assert cli.main(["run"]) == 1
    assert json.loads((state_dir() / "runner.json").read_text())["pins"] == ["aaa"]
    assert "ERROR" in log_text()
    monkeypatch.setenv("FAKE_UV_PRUNE_EXIT", "0")
    before = len(uv_calls(env))
    assert cli.main(["run"]) == 0
    assert uv_calls(env)[before]["args"][:2] == ["cache", "prune"]


def test_single_chore_option(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    chore("a.py", append_name("a"))
    chore("b.py", append_name("b"))
    assert cli.main(["run", "--chore", "b"]) == 0
    assert (env / "order").read_text().split() == ["b"]


def test_unknown_single_chore_exit_1(env):
    assert cli.main(["run", "--chore", "nope"]) == 1
    assert "nope" in log_text()


@pytest.mark.posix
def test_file_limit_raised_for_runner_and_chores(env):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
    try:
        chore(
            "a.py",
            """
            import resource
            open("limit", "w").write(str(resource.getrlimit(resource.RLIMIT_NOFILE)[0]))
            """,
        )
        assert cli.main(["run"]) == 0
        expected = min(hard, 10240)
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == expected
        assert (state_dir() / "limit").read_text() == str(expected)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.uv
@pytest.mark.network
def test_real_uv_runs_chore(tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(clone)], check=True)
    sha = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))  # the user's uv cache
    marker = tmp_path / "marker"
    chore(
        "real.py",
        f"""
        import housekeeping
        open({str(marker)!r}, "a").write(housekeeping.__file__ + "\\n")
        """,
        header=(
            "# /// script\n"
            '# requires-python = ">=3.12"\n'
            '# dependencies = ["housekeeping"]\n'
            "# [tool.uv.sources]\n"
            f'# housekeeping = {{ git = "{clone.as_uri()}", rev = "{sha}" }}\n'
            "# ///\n"
        ),
    )
    assert cli.main(["run"]) == 0
    assert len(marker.read_text().splitlines()) == 1
    private = cache_dir() / "housekeeping" / "uv"
    assert private.is_dir()
    assert private.is_relative_to(tmp_path / "home")
    clone.rename(tmp_path / "moved")
    monkeypatch.setenv("UV_DEFAULT_INDEX", "http://127.0.0.1:9/simple")
    assert cli.main(["run"]) == 0
    assert len(marker.read_text().splitlines()) == 2


def test_pin_warning_lands_in_log_file(env, capfd):
    chore("a.py", header="# /// script\n# not toml =\n# ///\n")
    assert cli.main(["run"]) == 0
    assert "cannot read the pins of" in log_text()
    assert "cannot read the pins of" not in capfd.readouterr().err


@pytest.mark.parametrize("value", ["abc", "0", "-5", "nan", "inf"])
def test_invalid_chore_timeout_warns_and_uses_default(env, monkeypatch, value):
    monkeypatch.setenv("HOUSEKEEPING_CHORE_TIMEOUT", value)
    chore("a.py", "")
    assert cli.main(["run"]) == 0
    assert "HOUSEKEEPING_CHORE_TIMEOUT" in log_text()
    assert "7200" in log_text()


@pytest.mark.posix
def test_file_limit_failure_warns_and_continues(env, monkeypatch):
    def refuse(which, limits):
        raise ValueError("current limit exceeds maximum limit")

    monkeypatch.setattr(resource, "setrlimit", refuse)
    monkeypatch.setattr(resource, "getrlimit", lambda which: (256, 2**30))
    chore("a.py", "")
    assert cli.main(["run"]) == 0
    assert "WARNING: cannot raise the file limit" in log_text()
    assert "chore a.py: ok" in log_text()


def test_hidden_files_are_not_run_and_not_logged_at_info(env, monkeypatch):
    monkeypatch.setenv("ORDER", str(env / "order"))
    chore("a.py", append_name("a"))
    chore("._a.py", "raise SystemExit(9)")
    chore(".#a.py", "raise SystemExit(9)")
    chore(".DS_Store", "x")
    assert cli.main(["run"]) == 0
    assert (env / "order").read_text().split() == ["a"]
    assert "skipped" not in log_text()


@pytest.mark.posix
def test_config_error_also_prints_file_limit_warning(env, monkeypatch, capfd):
    def refuse(which, limits):
        raise ValueError("too high")

    monkeypatch.setattr(resource, "setrlimit", refuse)
    monkeypatch.setattr(resource, "getrlimit", lambda which: (256, 2**30))
    config("log: [1]\n")
    assert cli.main(["run"]) == 1
    err = capfd.readouterr().err
    assert "cannot raise the file limit" in err
    assert "'log' must be a mapping" in err


def test_other_error_notes_do_not_fail_the_run(env, monkeypatch):
    monkeypatch.setattr(cli.RunnerState, "load", _loaded_with_error_note)
    chore("a.py", "")
    assert cli.main(["run"]) == 0


def _loaded_with_error_note(path):
    state = cli.RunnerState(path)
    state.note = Note(logging.ERROR, "some note")
    return state


def test_deeply_nested_config_exits_with_a_config_error(env, capfd):
    config("a: " + "[" * 200000)
    assert cli.main(["run"]) == 1
    assert "nested too deeply" in capfd.readouterr().err


# An OSError from the log, the state directory, the lock or chores/ -----


def _ran(env, monkeypatch):
    """Add a chore that leaves a marker, and return the marker path."""
    monkeypatch.setenv("ORDER", str(env / "order"))
    chore("a.py", append_name("a"))
    return env / "order"


def test_log_path_that_is_a_directory_falls_back_to_stderr(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (env / "logdir").mkdir()
    config(f"log:\n  path: {env / 'logdir'}\n")
    assert cli.main(["run"]) == 1
    err = capfd.readouterr().err
    assert f"cannot open the log {env / 'logdir'}" in err
    assert "chore a.py: ok" in err
    assert order.read_text().split() == ["a"]


def test_log_in_an_unwritable_directory_falls_back_to_stderr(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (env / "ro").mkdir()
    config(f"log:\n  path: {env / 'ro' / 'h.log'}\n")
    with unwritable(env / "ro"):
        assert cli.main(["run"]) == 1
    assert "cannot open the log" in capfd.readouterr().err
    assert order.read_text().split() == ["a"]


def test_log_parent_that_is_a_file_falls_back_to_stderr(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (env / "file").write_text("x")
    config(f"log:\n  path: {env / 'file' / 'sub' / 'h.log'}\n")
    assert cli.main(["run"]) == 1
    assert "cannot open the log" in capfd.readouterr().err
    assert order.read_text().split() == ["a"]


def test_log_that_is_a_directory_is_not_rotated(env):
    logdir = env / "logdir"
    logdir.mkdir()
    (logdir / "keep").write_text("x")
    config(f"log:\n  path: {logdir}\n  rotate:\n    size: 1\n    age: 1s\n")
    (state_dir()).mkdir(parents=True)
    (state_dir() / "runner.json").write_text(
        json.dumps({"version": 1, "log_started": time.time() - 100, "pins": []})
    )
    assert cli.main(["run"]) == 1
    assert (logdir / "keep").read_text() == "x"
    assert not (env / "logdir.1").exists()


@pytest.mark.parametrize("dry", [False, True])
def test_state_dir_that_is_a_file_exits_1_without_chores(env, monkeypatch, capfd, dry):
    order = _ran(env, monkeypatch)
    state_dir().parent.mkdir(parents=True)
    state_dir().write_text("x")
    assert cli.main(["run", *(["--dry-run"] if dry else [])]) == 1
    assert str(state_dir()) in capfd.readouterr().err
    assert not order.exists()


def test_state_dir_under_a_file_exits_1_without_chores(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (env / "file").write_text("x")
    monkeypatch.setenv("XDG_STATE_HOME", str(env / "file" / "state"))
    assert cli.main(["run"]) == 1
    assert "ERROR" in capfd.readouterr().err
    assert not order.exists()


def test_run_lock_that_is_a_directory_exits_1_without_chores(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (state_dir() / "run.lock").mkdir(parents=True)
    assert cli.main(["run"]) == 1
    assert "run.lock" in capfd.readouterr().err
    assert not order.exists()


def test_unreadable_chores_dir_exits_1(env, capfd):
    chore("a.py", "")
    directory = config_dir() / "chores"
    with unlistable(directory):
        assert cli.main(["run"]) == 1
    assert f"cannot list {directory}" in log_text()
    assert "ERROR" in log_text()


@pytest.mark.posix
def test_log_in_an_unsearchable_directory_falls_back_to_stderr(env, monkeypatch, capfd):
    order = _ran(env, monkeypatch)
    (env / "locked").mkdir()
    config(f"log:\n  path: {env / 'locked' / 'h.log'}\n")
    (env / "locked").chmod(0)
    try:
        assert cli.main(["run"]) == 1
    finally:
        (env / "locked").chmod(0o700)
    assert "cannot open the log" in capfd.readouterr().err
    assert order.read_text().split() == ["a"]


def test_unwritable_state_dir_reports_the_runner_state_error(env, capfd):
    state_dir().mkdir(parents=True)
    (state_dir() / "run.lock").write_text("")
    config("log:\n  path: null\n")
    chore("a.py", header=pin_header("aaa"))
    with unwritable(state_dir()):
        assert cli.main(["run"]) == 1
    err = capfd.readouterr().err
    assert "cannot save" in err and "runner.json" in err


def _dump_env(env, monkeypatch):
    monkeypatch.setenv("OUT", str(env / "env.json"))
    chore(
        "a.py",
        """
        import json, os
        keys = ("UV_CACHE_DIR", "HOUSEKEEPING_USER_UV_CACHE_DIR")
        json.dump({k: os.environ.get(k) for k in keys}, open(os.environ["OUT"], "w"))
        """,
    )


def test_user_uv_cache_dir_reaches_chores_separately(env, monkeypatch):
    _dump_env(env, monkeypatch)
    monkeypatch.setenv("UV_CACHE_DIR", "/user/cache")
    assert cli.main(["run"]) == 0
    seen = json.loads((env / "env.json").read_text())
    assert seen["UV_CACHE_DIR"] == str(cache_dir() / "housekeeping" / "uv")
    assert seen["HOUSEKEEPING_USER_UV_CACHE_DIR"] == "/user/cache"


def test_unset_user_uv_cache_dir_is_not_passed(env, monkeypatch):
    _dump_env(env, monkeypatch)
    monkeypatch.setenv("HOUSEKEEPING_USER_UV_CACHE_DIR", "/stale")
    assert cli.main(["run"]) == 0
    seen = json.loads((env / "env.json").read_text())
    assert seen["HOUSEKEEPING_USER_UV_CACHE_DIR"] is None
