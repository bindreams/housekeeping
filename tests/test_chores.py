import logging
import os
import select
import signal
import socket
import subprocess
import sys
from contextlib import closing, suppress

import psutil
import pytest
from conftest import before

from housekeeping import chores, cli
from housekeeping.platform import ChoreProcess

pytestmark = pytest.mark.posix  # sessions, killpg and signal.pause
LOGGER = logging.getLogger(__name__)

GRANDCHILD = """
import os, signal, subprocess, sys
code = "import os, signal; os.write(1, b'x'); signal.pause()"
subprocess.Popen([sys.executable, "-c", code])
signal.pause()
"""

_REAL_POPEN = subprocess.Popen  # the tests replace subprocess.Popen


class _RecordedPopen(subprocess.Popen):
    instance = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).instance = self


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(143), RuntimeError("boom")])
def test_run_kills_the_group_and_reaps_the_child_on_any_exception(monkeypatch, error):
    reader, writer = os.pipe()

    def wait(self, timeout):
        assert os.read(reader, 1) == b"x"  # the grandchild is ready
        raise error

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    _RecordedPopen.instance = None
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    gone = False
    try:
        with pytest.raises(type(error)):
            chores.run(
                [sys.executable, "-c", GRANDCHILD],
                env=dict(os.environ), cwd=None, out=writer, timeout=3.0, logger=LOGGER,
            )  # fmt: skip
        assert _RecordedPopen.instance.returncode is not None
        os.close(writer)
        writer = -1
        # EOF means that every process holding the pipe has exited: no member of the group is left.
        assert os.read(reader, 4096) == b""
        gone = True
    finally:
        process = _RecordedPopen.instance
        if process is not None:
            if not gone:  # after the proof the group id may belong to another group
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.close(reader)
        if writer != -1:
            os.close(writer)


# A termination signal while the chore starts ==========================================


class _SignalAfterFork(subprocess.Popen):
    """Popen that receives the signal inside its constructor, after the fork and the exec."""

    signum = signal.SIGTERM
    instance = None

    def _execute_child(self, *args, **kwargs):
        type(self).instance = self  # the pid exists only once the fork is done
        super()._execute_child(*args, **kwargs)
        signal.raise_signal(type(self).signum)


def _signal_before_popen(signum):
    def start(*args, **kwargs):
        signal.raise_signal(signum)
        start.instance = _REAL_POPEN(*args, **kwargs)
        return start.instance

    start.instance = None
    return start


def _signal_after_popen(signum):
    def start(*args, **kwargs):
        start.instance = _REAL_POPEN(*args, **kwargs)
        signal.raise_signal(signum)  # Popen has returned, `chores.run` has not bound the process
        return start.instance

    start.instance = None
    return start


def _after_fork(signum):
    _SignalAfterFork.signum = signum
    _SignalAfterFork.instance = None
    return _SignalAfterFork


def _group_is_gone(reader: int) -> bool:
    """Read the pipe to EOF. 60 s is the failure bound on the exit of the child processes."""
    while True:
        ready, _, _ = select.select([reader], [], [], 60)
        if not ready:
            return False
        if not os.read(reader, 4096):
            return True


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("signum", ["SIGTERM", "SIGHUP", "SIGINT"])
@pytest.mark.parametrize("point", [_signal_before_popen, _after_fork, _signal_after_popen])
def test_termination_while_the_chore_starts_kills_its_group(monkeypatch, point, signum):
    signum = signal.Signals[signum]
    reader, writer = os.pipe()
    factory = point(signum)
    monkeypatch.setattr(subprocess, "Popen", factory)
    gone = False
    try:
        with cli._exit_on_termination(), pytest.raises(BaseException) as raised:
            chores.run(
                [sys.executable, "-c", GRANDCHILD],
                env=dict(os.environ), cwd=None, out=writer, timeout=60.0, logger=LOGGER,
            )  # fmt: skip
        if signum == signal.SIGINT:  # Ctrl-C ends the runner as it does outside the window
            assert type(raised.value) is KeyboardInterrupt
        else:
            assert type(raised.value) is SystemExit
            assert raised.value.code == 128 + signum
        os.close(writer)
        writer = -1
        gone = _group_is_gone(reader)
        assert gone, "a member of the chore's group survived"
        if factory.instance is not None:  # a signal before the start may leave no child at all
            assert factory.instance.returncode is not None  # reaped
    finally:
        process = factory.instance
        if process is not None:
            if not gone:  # after the proof the group id may belong to another group
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.close(reader)
        if writer != -1:
            os.close(writer)


# A termination signal while the chore is killed =======================================


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("ended_by", ["time limit", "signal", "error"])
def test_termination_while_the_chore_is_killed_waits_for_the_kill(monkeypatch, ended_by):
    """The first signal decides the exit. Without the hold, it would keep `killpg` from its work."""
    reader, writer = os.pipe()
    real = ChoreProcess.wait

    def wait(self, timeout):
        if ended_by == "signal":
            signal.raise_signal(signal.SIGHUP)
        if ended_by == "error":
            raise ValueError("boom")
        return real(self, timeout)

    def signals():
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    signalled = before(monkeypatch, os, "killpg", signals)
    try:
        with cli._exit_on_termination(), pytest.raises(SystemExit) as raised:
            chores.run(
                [sys.executable, "-c", GRANDCHILD],
                env=dict(os.environ), cwd=None, out=writer, timeout=0, logger=LOGGER,
            )  # fmt: skip
        assert signalled()
        assert raised.value.code == 128 + (
            signal.SIGHUP if ended_by == "signal" else signal.SIGTERM
        )
        os.close(writer)
        writer = -1
        assert _group_is_gone(reader), "a member of the chore's group survived"
    finally:
        os.close(reader)
        if writer != -1:
            os.close(writer)


# A termination signal just after the chore ended =====================================

# The child answers on the socket that is its stdout, for as long as nobody kills it.
LEAVES_A_CHILD = """
import os, subprocess, sys
os.write(1, b"%d\\n" % os.getpid())
subprocess.Popen([sys.executable, "-c", "import os; os.write(1, os.read(1, 1))"])
"""
LEAVES_NOTHING = "import os; os.write(1, b'%d\\n' % os.getpid())"


@pytest.fixture
def line():
    """Two connected sockets: the one of the test, and the stdout of the chore."""
    ours, theirs = socket.socketpair()
    with closing(ours), closing(theirs):
        yield ours, theirs


def _run_until_signalled(code, line):
    with cli._exit_on_termination(), pytest.raises(SystemExit) as raised:
        chores.run(
            [sys.executable, "-c", code],
            env=dict(os.environ), cwd=None, out=line[1].fileno(), timeout=60, logger=LOGGER,
        )  # fmt: skip
    assert raised.value.code == 128 + signal.SIGTERM
    line[1].close()


def _pid_of_chore(ours):
    digits = b""
    while not digits.endswith(b"\n"):
        digits += (digit := ours.recv(1))
        assert digit, "the chore ended without its pid"
    return int(digits)


def _child_answers(ours):
    try:
        ours.sendall(b"y")
        return ours.recv(1) == b"y"
    except (BrokenPipeError, ConnectionResetError):
        return False


def _signal_inside_waitpid(monkeypatch):
    """The signal arrives when the system has reaped the chore and Python has not stored it."""
    real, todo = os.waitpid, [signal.SIGTERM]

    def waitpid(pid, options):
        result = real(pid, options)
        if result[0] and todo:
            signal.raise_signal(todo.pop())
        return result

    monkeypatch.setattr(os, "waitpid", waitpid)


def _signal_after_wait(monkeypatch):
    real = ChoreProcess.wait

    def wait(self, timeout):
        code = real(self, timeout)
        signal.raise_signal(signal.SIGTERM)
        return code

    monkeypatch.setattr(ChoreProcess, "wait", wait)


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("point", [_signal_inside_waitpid, _signal_after_wait])
def test_a_signal_after_the_chore_is_reaped_reaches_no_group(monkeypatch, line, point):
    """The child stands for a foreign group: it has the group ID that the reaped chore had."""
    point(monkeypatch)
    _run_until_signalled(LEAVES_A_CHILD, line)
    _pid_of_chore(line[0])
    assert _child_answers(line[0])


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("code", [LEAVES_A_CHILD, LEAVES_NOTHING])
def test_a_signal_before_the_ended_chore_is_reaped_ends_what_it_left(monkeypatch, line, code):
    def wait(self, timeout):
        chore = psutil.Process(_pid_of_chore(line[0]))
        while chore.status() != psutil.STATUS_ZOMBIE:
            pass
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    _RecordedPopen.instance = None
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    _run_until_signalled(code, line)
    assert not _child_answers(line[0])
    assert _RecordedPopen.instance.returncode is not None  # reaped


def test_the_exit_code_is_known_when_the_runner_started_with_sigchld_ignored(line):
    """The system then reaps each child itself, so its ID could be used again at any time."""
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        status = chores.run(
            [sys.executable, "-c", "raise SystemExit(3)"],
            env=dict(os.environ), cwd=None, out=line[1].fileno(), timeout=60, logger=LOGGER,
        )  # fmt: skip
    finally:
        signal.signal(signal.SIGCHLD, previous)
    assert status == "exit 3"
