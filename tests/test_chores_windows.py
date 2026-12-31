"""How the runner starts, awaits and kills a chore on Windows, with real processes."""

import _thread
import _winapi
import ctypes
import functools
import gc
import logging
import msvcrt
import operator
import os
import select
import signal
import socket
import struct
import subprocess
import sys
from contextlib import ExitStack

import psutil
import pytest
from conftest import (
    HOLD,
    HOLD_WITH_A_CHILD,
    HOLD_WITH_A_CHILD_THAT_DENIES,
    before,
    handles,
    without_debug_privilege,
)

from housekeeping.platform import ChoreProcess, _win32, _windows
from housekeeping_runner import chores, cli

pytestmark = pytest.mark.windows
LOGGER = logging.getLogger(__name__)


def run(source, *, out=None, timeout=60.0):
    """60 s is the failure bound."""
    with open(os.devnull, "wb") as null:
        return chores.run(
            [sys.executable, "-c", source],
            env=dict(os.environ), cwd=None, out=out or null.fileno(), timeout=timeout, logger=LOGGER,
        )  # fmt: skip


def before_wait(monkeypatch, act):
    """Call act() when the runner starts to wait for the chore."""
    real = ChoreProcess.wait

    def wait(self, timeout):
        act()
        return real(self, timeout)

    monkeypatch.setattr(ChoreProcess, "wait", wait)


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(149), ValueError("boom")])
def test_any_exception_kills_the_whole_tree_before_run_returns(monkeypatch, waiting, error):
    tree = []

    def fail():
        tree.extend([waiting(), waiting()])
        raise error

    before_wait(monkeypatch, fail)
    with pytest.raises(type(error)):
        run(HOLD_WITH_A_CHILD)
    assert [process.has_ended() for process in tree] == [True, True]


def test_what_a_chore_leaves_running_ends_with_it(monkeypatch, waiting):
    left = []

    def let_the_chore_end():
        left.append(waiting())
        waiting().release()

    before_wait(monkeypatch, let_the_chore_end)
    detached = "stdout=subprocess.PIPE, creationflags=subprocess.DETACHED_PROCESS)"
    assert run(HOLD_WITH_A_CHILD.replace("stdout=subprocess.PIPE)", detached)) == "ok"
    assert left[0].has_ended()


def test_a_signal_wakes_the_runner_while_it_waits(monkeypatch, waiting):
    """The handler here does not end the runner, so the wait goes on until the chore ends."""
    process = []
    before_wait(monkeypatch, lambda: process.append(waiting()))
    real = _winapi.WaitForMultipleObjects
    signals = [functools.partial(_thread.interrupt_main, signal.SIGBREAK)]

    def wait(*args):
        """`map` calls both from C. So Python cannot run the handler before the wait begins."""
        calls = [*signals, functools.partial(real, *args)]
        signals.clear()
        return list(map(operator.call, calls))[-1]

    monkeypatch.setattr(_winapi, "WaitForMultipleObjects", wait)
    saved = signal.signal(signal.SIGBREAK, lambda *_: process[0].release())
    try:
        assert run(HOLD) == "ok"
    finally:
        signal.signal(signal.SIGBREAK, saved)


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("change", ["set", "restored"])
def test_a_signal_during_a_change_of_the_wakeup_descriptor_leaves_none_set(monkeypatch, change):
    """One left behind gets the number of the next signal, whatever file it stands for by then."""
    real, todo = signal.set_wakeup_fd, ["set", "restored"]

    def set_wakeup_fd(*args, **kwargs):
        previous = real(*args, **kwargs)
        if todo.pop(0) == change:
            signal.raise_signal(signal.SIGTERM)
        return previous

    with monkeypatch.context() as patch:
        patch.setattr(signal, "set_wakeup_fd", set_wakeup_fd)
        with cli._exit_on_termination(), pytest.raises(SystemExit) as raised:
            run("")
    assert raised.value.code == 128 + signal.SIGTERM
    assert todo == []
    assert signal.set_wakeup_fd(-1) == -1


@pytest.mark.parametrize("timeout", [1e7, 1e300])  # 0xFFFFFFFF ms are 4.3e6 s
def test_a_time_limit_can_be_longer_than_one_wait_of_windows(timeout):
    assert run("raise SystemExit(7)", timeout=timeout) == "exit 7"


# While the tree is killed =====


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("ended_by", ["the time limit", "a signal", "the end of the chore"])
@pytest.mark.parametrize(("owner", "name"), [(_win32, "terminate_job"), (psutil, "pids")])
def test_termination_while_the_tree_is_killed_waits_for_the_kill(
    monkeypatch, waiting, ended_by, owner, name
):
    """`pids` is asked after the kill, to wait for the end. The first signal decides the exit."""
    tree = []

    def act():
        tree.extend([waiting(), waiting()])
        if ended_by == "a signal":
            signal.raise_signal(signal.SIGTERM)
        if ended_by == "the end of the chore":
            tree[1].release()

    def signals():
        signal.raise_signal(signal.SIGBREAK)
        signal.raise_signal(signal.SIGINT)

    before_wait(monkeypatch, act)
    signalled = before(monkeypatch, owner, name, signals)
    timeout = 0 if ended_by == "the time limit" else 60.0
    with cli._exit_on_termination(), pytest.raises(SystemExit) as raised:
        run(HOLD_WITH_A_CHILD, timeout=timeout)
    ended = [process.has_ended() for process in tree]
    assert signalled()
    assert ended == [True, True]
    first = signal.SIGTERM if ended_by == "a signal" else signal.SIGBREAK
    assert raised.value.code == 128 + first


def _only_error(caplog):
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    return record.getMessage()


def test_a_kill_that_fails_is_logged_and_leaves_no_wakeup_descriptor_no_socket_and_no_job(
    monkeypatch, waiting, caplog
):
    """The close of its job ends the chore."""
    real, sockets, chore = _windows._socket_pair, [], []

    def socket_pair():
        sockets.extend(pair := real())
        return pair

    before_wait(monkeypatch, lambda: chore.append(waiting()))
    monkeypatch.setattr(_windows, "_socket_pair", socket_pair)
    monkeypatch.setattr(_win32, "terminate_job", _refuse)
    assert run(HOLD, timeout=0) == "timed out"
    assert "may still run" in _only_error(caplog)
    assert signal.set_wakeup_fd(-1) == -1
    assert [end.fileno() for end in sockets] == [-1, -1]
    assert chore[0].has_ended(within=60)


def test_the_log_says_timed_out_before_the_runner_waits_for_a_chore_that_does_not_end(
    monkeypatch, waiting, caplog
):
    """The kill does not reach the chore, which ends once the log has been read."""
    chore, logged = [], []

    def read_the_log():
        logged.extend(caplog.messages)
        chore[0].release()

    caplog.set_level(logging.INFO, logger=LOGGER.name)
    before_wait(monkeypatch, lambda: chore.append(waiting()))
    monkeypatch.setattr(_win32, "terminate_job", lambda job: None)
    before(monkeypatch, subprocess.Popen, "wait", read_the_log)
    assert run(HOLD, timeout=0) == "timed out"
    assert logged == ["The runner kills the chore: timed out"]


def test_a_tree_that_cannot_be_ended_after_the_chore_is_an_error(monkeypatch, caplog):
    monkeypatch.setattr(_win32, "terminate_job", _refuse)
    assert run("") == "exit code unknown"
    assert "refused" in _only_error(caplog)


def test_an_error_of_the_wait_kills_the_chore_and_the_next_one_runs(monkeypatch, waiting):
    chore = []

    def fail(self, timeout):
        chore.append(waiting())
        _refuse()

    with monkeypatch.context() as patch:
        patch.setattr(ChoreProcess, "wait", fail)
        assert run(HOLD).startswith("cannot wait (")
    assert chore[0].has_ended()
    assert run("") == "ok"


def test_a_process_that_denies_its_own_user_is_named_and_not_awaited(monkeypatch, waiting, caplog):
    """A debugger that does not go on keeps the process from its end. The log names the process
    before the runner waits for the chore, which may not end either.
    """
    tree, logged, kernel32 = [], [], ctypes.WinDLL("kernel32", use_last_error=True)
    with ExitStack() as stack:

        def act():
            tree.extend([waiting(), waiting()])
            assert kernel32.DebugActiveProcess(tree[0].pid)
            stack.callback(kernel32.DebugActiveProcessStop, tree[0].pid)
            stack.enter_context(without_debug_privilege())
            with pytest.raises(PermissionError):
                _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, tree[0].pid)

        before_wait(monkeypatch, act)
        before(monkeypatch, subprocess.Popen, "wait", lambda: logged.extend(caplog.records))
        status = run(HOLD_WITH_A_CHILD_THAT_DENIES, timeout=0)
        ended = [process.has_ended() for process in tree]
    assert status == "timed out"
    assert ended == [False, True]
    [record] = caplog.records
    assert logged == [record]
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(f": python.exe ({tree[0].pid})")
    assert tree[0].has_ended(within=60)


def test_no_process_of_the_system_is_named(caplog):
    with without_debug_privilege():
        assert run("") == "ok"
    assert caplog.records == []


# While the chore starts =====


def _signal_before_popen(monkeypatch, signum):
    _replace_popen(monkeypatch, before=lambda: signal.raise_signal(signum))


def _signal_after_popen(monkeypatch, signum):
    _replace_popen(monkeypatch, after=lambda: signal.raise_signal(signum))


def _signal_after_start(monkeypatch, signum):
    real = ChoreProcess.start

    def start(*args, **kwargs):
        process = real(*args, **kwargs)
        signal.raise_signal(signum)
        return process

    monkeypatch.setattr(ChoreProcess, "start", start)


def _replace_popen(monkeypatch, *, before=lambda: None, after=lambda: None):
    real = subprocess.Popen

    def popen(*args, **kwargs):
        before()
        process = real(*args, **kwargs)
        after()
        return process

    monkeypatch.setattr(subprocess, "Popen", popen)


@pytest.fixture
def started(monkeypatch):
    """Every Popen object that this process makes."""
    found, real = [], subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        real(self, *args, **kwargs)
        found.append(self)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return found


@pytest.mark.usefixtures("default_signals", "waiting")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGBREAK, signal.SIGINT])
@pytest.mark.parametrize("point", [_signal_before_popen, _signal_after_popen, _signal_after_start])
def test_termination_while_the_chore_starts_kills_it(monkeypatch, started, point, signum):
    point(monkeypatch, signum)
    with cli._exit_on_termination(), pytest.raises(BaseException) as raised:
        run(HOLD)
    if signum == signal.SIGINT:
        assert type(raised.value) is KeyboardInterrupt
    else:
        assert type(raised.value) is SystemExit
        assert raised.value.code == 128 + signum
    [process] = started
    assert process.returncode is not None


def test_a_chore_runs_nothing_before_it_is_in_its_job(monkeypatch, started):
    """A child that it starts earlier would not be in the job."""
    seen = []

    def wait_until_stopped():
        """Windows shows a new process as running until its first thread reaches the stop."""
        process = psutil.Process(started[-1].pid)
        while process.status() != psutil.STATUS_STOPPED:
            assert started[-1].poll() is None, "it ran to its end"
        seen.append(started[-1])

    _replace_popen(monkeypatch, after=wait_until_stopped)
    assert run("") == "ok"
    assert seen == started


def _refuse(*args):
    raise PermissionError(13, "refused")


def _refuse_by_psutil(self):
    raise psutil.AccessDenied(self.pid)


def _handles_without_garbage():
    """Without the handles that the garbage of earlier tests holds. A collection during the test
    would close them.
    """
    gc.collect()
    return handles()


@pytest.mark.parametrize(
    ("owner", "name", "refusal"),
    [
        (_win32, "create_job", _refuse),
        (_win32, "assign_to_job", _refuse),
        (psutil.Process, "resume", _refuse_by_psutil),
        (socket.socket, "accept", _refuse),
    ],
)
def test_a_start_that_fails_leaves_no_process_and_no_handle(
    monkeypatch, started, owner, name, refusal
):
    assert run("") == "ok"  # what the first start of a process keeps is there now
    started.clear()
    monkeypatch.setattr(owner, name, refusal)
    with open(os.devnull, "wb") as null:
        before = _handles_without_garbage()
        status = run("", out=null.fileno())
        assert all(process.returncode is not None for process in started)
        started.clear()  # each holds its process handle
        assert handles() == before
    assert status.startswith("cannot start (")


@pytest.mark.parametrize("failure", ["refused", "reset", "a stranger is first"])
def test_a_connection_to_itself_that_fails_is_an_error_and_not_a_wait(monkeypatch, failure):
    """The runner holds its lock meanwhile, so no later run could clean anything."""
    connect, accept = socket.socket.connect, socket.socket.accept

    def failing_connect(self, address):
        if failure == "a stranger is first":
            connect(other, address)
            connect(self, address)
            return
        connect(self, other.getsockname())
        if failure == "reset":
            peer, _ = accept(other)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
            peer.close()

    def accept_without_a_wait(self):
        ready = self.gettimeout() == 0 or select.select([self], [], [], 0)[0]
        assert ready, "The accept would wait for ever."
        return accept(self)

    assert run("") == "ok"  # what the first start of a process keeps is there now
    with socket.socket() as other, open(os.devnull, "wb") as null:
        if failure != "a stranger is first":
            other.bind(("127.0.0.1", 0))
        if failure == "reset":
            other.listen()
        before = _handles_without_garbage()
        with monkeypatch.context() as patch:
            patch.setattr(socket.socket, "connect", failing_connect)
            patch.setattr(socket.socket, "accept", accept_without_a_wait)
            status = run("", out=null.fileno())
        assert handles() == before
    assert status.startswith("cannot start (")
    assert run("") == "ok"


def test_a_program_that_does_not_exist_cannot_start():
    with open(os.devnull, "wb") as null:
        out, env = null.fileno(), dict(os.environ)
        before = _handles_without_garbage()
        status = chores.run(
            ["no-such-program"], env=env, cwd=None, out=out, timeout=60.0, logger=LOGGER
        )
        assert handles() == before
    assert status.startswith("cannot start (")


def test_a_chore_inherits_no_handle_but_its_output(monkeypatch):
    reader, writer = os.pipe()
    os.set_inheritable(writer, True)
    monkeypatch.setenv("LEAK", str(msvcrt.get_osfhandle(writer)))
    try:
        status = run(
            "import msvcrt, os\n"
            "os.write(msvcrt.open_osfhandle(int(os.environ['LEAK']), os.O_WRONLY), b'leaked')\n"
        )
    finally:
        os.close(writer)
        with open(reader, "rb") as pipe:
            leaked = pipe.read()
    assert leaked == b""
    assert status in ("ok", "exit 1")  # ok: the number stands for another handle in the chore
