import logging
import os
import select
import signal
import subprocess
import sys
from contextlib import suppress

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


class _InterruptedPopen(subprocess.Popen):
    """wait() raises once the grandchild is ready, as a signal handler or Ctrl-C would.

    Readiness is a byte on the pipe that the chore and the grandchild hold as stdout.
    """

    instance = None
    reader = -1
    error: BaseException = KeyboardInterrupt()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).instance = self

    def wait(self, timeout=None):
        if timeout is not None:
            assert os.read(type(self).reader, 1) == b"x"
            raise type(self).error
        return super().wait()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(143), RuntimeError("boom")])
def test_run_kills_the_group_and_reaps_the_child_on_any_exception(monkeypatch, error):
    reader, writer = os.pipe()
    _InterruptedPopen.reader, _InterruptedPopen.error = reader, error
    monkeypatch.setattr(subprocess, "Popen", _InterruptedPopen)
    gone = False
    try:
        with pytest.raises(type(error)):
            chores.run(
                [sys.executable, "-c", GRANDCHILD],
                env=dict(os.environ), cwd=None, out=writer, timeout=3.0, logger=LOGGER,
            )  # fmt: skip
        assert _InterruptedPopen.instance.returncode is not None
        os.close(writer)
        writer = -1
        # EOF means that every process holding the pipe has exited: no member of the group is left.
        assert os.read(reader, 4096) == b""
        gone = True
    finally:
        process = _InterruptedPopen.instance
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
