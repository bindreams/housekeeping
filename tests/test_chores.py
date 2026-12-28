import _thread
import errno
import functools
import logging
import operator
import os
import select
import selectors
import signal
import socket
import subprocess
import sys
import threading
from contextlib import closing, suppress

import psutil
import pytest
from conftest import before

from housekeeping.platform import ChoreProcess
from housekeeping_runner import chores, cli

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
STAYS_WITH_A_CHILD = """
import os, signal, subprocess, sys
subprocess.Popen([sys.executable, "-c", "import os; os.write(1, os.read(1, 1))"])
os.write(1, b"%d\\n" % os.getpid())
signal.pause()
"""
LEAVES_NOTHING = "import os; os.write(1, b'%d\\n' % os.getpid())"


@pytest.fixture
def line():
    """Two connected sockets: the one of the test, and the stdout of the chore."""
    ours, theirs = socket.socketpair()
    with closing(ours), closing(theirs):
        yield ours, theirs


def _run(code, line, *, timeout=60):
    return chores.run(
        [sys.executable, "-c", code],
        env=dict(os.environ), cwd=None, out=line[1].fileno(), timeout=timeout, logger=LOGGER,
    )  # fmt: skip


def _run_until_signalled(code, line):
    with cli._exit_on_termination(), pytest.raises(SystemExit) as raised:
        _run(code, line)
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


def _signal_after_finish(monkeypatch):
    real = ChoreProcess.finish

    def finish(self):
        code = real(self)
        signal.raise_signal(signal.SIGTERM)
        return code

    monkeypatch.setattr(ChoreProcess, "finish", finish)


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("point", [_signal_inside_waitpid, _signal_after_finish])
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
        status = _run("raise SystemExit(3)", line)
    finally:
        signal.signal(signal.SIGCHLD, previous)
    assert status == "exit 3"


# The wait for the end of the chore =====================================================


@pytest.mark.parametrize(
    ("end", "status"),
    [
        ("pass", "ok"),
        ("raise SystemExit(255)", "exit 255"),
        ("os.kill(os.getpid(), signal.SIGKILL)", "exit -9"),
        ("os.kill(os.getpid(), signal.SIGTERM)", "exit -15"),
    ],
)
def test_the_status_tells_how_the_chore_ended(line, end, status):
    assert _run(f"import os, signal; {end}", line) == status


def test_a_chore_that_ended_before_the_wait_has_its_exit_code(monkeypatch, line):
    real = ChoreProcess._end_of

    def end_of(pid):
        _until(pid, psutil.STATUS_ZOMBIE)
        return real(pid)

    monkeypatch.setattr(ChoreProcess, "_end_of", staticmethod(end_of))
    assert _run("raise SystemExit(3)", line) == "exit 3"


def test_a_chore_that_stops_itself_reaches_the_time_limit(monkeypatch, line):
    """A runner that takes the stop for the end reaps the chore, which here goes on and ends."""
    pid, real = [], ChoreProcess.wait

    def wait(self, timeout):
        pid.append(_pid_of_chore(line[0]))
        _until(pid[0], psutil.STATUS_STOPPED)
        return real(self, timeout)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    before(monkeypatch, os, "waitpid", lambda: os.kill(pid[0], signal.SIGCONT), lambda *_: pid)
    code = f"{LEAVES_NOTHING}; import signal; os.kill(os.getpid(), signal.SIGSTOP); os._exit(5)"
    assert _run(code, line, timeout=0) == "timed out"
    line[1].close()
    assert line[0].recv(1) == b""  # EOF: the chore is gone


@pytest.mark.linux
def test_a_stop_is_no_end_for_the_thread_that_waits(monkeypatch, line):
    """What its call says of a stopped chore, asked before the chore goes on."""
    real, seen = os.waitid, []

    def waitid(kind, pid, options):
        _until(pid, psutil.STATUS_STOPPED)
        seen.append(real(kind, pid, options | os.WNOHANG))
        os.kill(pid, signal.SIGCONT)
        return real(kind, pid, options)

    monkeypatch.setattr(os, "waitid", waitid)
    code = "import os, signal; os.kill(os.getpid(), signal.SIGSTOP); os._exit(5)"
    assert _run(code, line) == "exit 5"
    assert seen == [None]


def _until(pid, status):
    process = psutil.Process(pid)
    while process.status() != status:
        pass


def test_a_signal_wakes_the_wait_that_it_precedes(monkeypatch, line):
    """The handler here does not end the runner. It ends the chore."""
    woken = []

    class Poll:
        def __init__(self):
            self._real = select.poll()
            self.register = self._real.register

        def poll(self, timeout):
            if woken:
                return self._real.poll(timeout)
            # `map` calls both from C. So Python cannot run the handler before the poll.
            signalled = functools.partial(_thread.interrupt_main, signal.SIGTERM)
            ready = list(map(operator.call, [signalled, functools.partial(self._real.poll, 0)]))[-1]
            woken.append(bool(ready))
            return ready

    monkeypatch.setattr(selectors.PollSelector, "_selector_cls", Poll)
    saved = signal.signal(signal.SIGTERM, lambda *_: line[0].sendall(b"y"))
    try:
        assert _run("import os; os.read(1, 1)", line) == "ok"
    finally:
        signal.signal(signal.SIGTERM, saved)
    assert woken == [True]


@pytest.mark.usefixtures("default_signals")
@pytest.mark.parametrize("change", ["set", "restored"])
def test_a_signal_during_a_change_of_the_wakeup_descriptor_leaves_none_set(
    monkeypatch, line, change
):
    """One left behind gets the number of the next signal, whatever file it stands for by then."""
    real, todo = signal.set_wakeup_fd, ["set", "restored"]

    def set_wakeup_fd(*args, **kwargs):
        previous = real(*args, **kwargs)
        if todo.pop(0) == change:
            signal.raise_signal(signal.SIGTERM)
        return previous

    with monkeypatch.context() as patch:
        patch.setattr(signal, "set_wakeup_fd", set_wakeup_fd)
        _run_until_signalled("pass", line)
    assert todo == []
    assert signal.set_wakeup_fd(-1) == -1


@pytest.mark.parametrize("timeout", [1e7, 1e300])  # poll takes at most 2**31 ms, 2.1e6 s
def test_a_time_limit_can_be_longer_than_one_poll(line, timeout):
    assert _run("raise SystemExit(7)", line, timeout=timeout) == "exit 7"


# A chore that the runner may not kill =================================================

ANSWERS = "import os; os.write(1, os.read(1, 1))"
RUNNER_THAT_MAY_NOT_KILL = f"""
import logging, os, sys
from housekeeping_runner import chores
from housekeeping.platform import ChoreProcess

def refuse(self):
    raise PermissionError(1, "the chore is another user's")

ChoreProcess._kill_group = refuse
status = chores.run(
    [sys.executable, "-c", {ANSWERS!r}],
    env=dict(os.environ), cwd=None, out=int(sys.argv[1]), timeout=0, logger=logging.getLogger(),
)
print(status)
"""


def _refuse(*args):
    raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))


def _only_error(caplog):
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    return record.getMessage()


@pytest.fixture
def new_threads():
    """The threads that began since the test did."""
    earlier = set(threading.enumerate())
    return lambda: set(threading.enumerate()) - earlier


def test_the_runner_exits_while_a_chore_that_it_may_not_kill_goes_on(line):
    out = line[1].fileno()
    runner = subprocess.run(
        [sys.executable, "-c", RUNNER_THAT_MAY_NOT_KILL, str(out)],
        pass_fds=[out], capture_output=True, text=True, check=True,
        timeout=60,  # failure bound: a runner that never exits
    )  # fmt: skip
    assert runner.stdout == "timed out\n"
    assert "may still run" in runner.stderr and "another user's" in runner.stderr
    line[1].close()
    assert _child_answers(line[0])


def test_a_kill_that_fails_is_logged_and_leaves_no_wakeup_descriptor_and_no_socket(
    monkeypatch, line, caplog, new_threads
):
    real, sockets = socket.socketpair, []

    def socketpair():
        sockets.extend(pair := real())
        return pair

    monkeypatch.setattr(socket, "socketpair", socketpair)
    monkeypatch.setattr(ChoreProcess, "_kill_group", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    assert _run(ANSWERS, line, timeout=0) == "timed out"
    assert "may still run" in _only_error(caplog)
    assert signal.set_wakeup_fd(-1) == -1
    assert [end.fileno() for end in sockets] == [-1, -1]
    line[1].close()
    assert _child_answers(line[0])
    for thread in new_threads():
        thread.join()
    _RecordedPopen.instance.wait()


@pytest.mark.usefixtures("default_signals")
def test_a_signal_ends_the_runner_though_the_kill_fails(monkeypatch, line, caplog):
    def wait(self, timeout):
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    monkeypatch.setattr(ChoreProcess, "_kill_group", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    _run_until_signalled(ANSWERS, line)
    assert "may still run" in _only_error(caplog)
    assert _child_answers(line[0])
    _RecordedPopen.instance.wait()


@pytest.mark.linux
def test_the_thread_of_a_chore_that_goes_on_accepts_that_another_wait_reaps_it(
    monkeypatch, line, new_threads
):
    """The next Popen reaps every ended child whose object is gone. Here, the reap comes first."""
    real, reaped, unhandled = os.waitid, threading.Event(), []

    def waitid(*args):
        reaped.wait()
        return real(*args)

    monkeypatch.setattr(os, "waitid", waitid)
    monkeypatch.setattr(threading, "excepthook", unhandled.append)
    monkeypatch.setattr(ChoreProcess, "_kill_group", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    assert _run(ANSWERS, line, timeout=0) == "timed out"
    assert _child_answers(line[0])
    _RecordedPopen.instance.wait()
    reaped.set()
    for thread in new_threads():
        thread.join()
    assert unhandled == []


# Other errors of the system ===========================================================


def test_a_chore_that_cannot_be_reaped_has_no_exit_code(monkeypatch, line, caplog):
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    with monkeypatch.context() as patch:
        patch.setattr(os, "waitpid", _refuse)
        assert _run("pass", line) == "exit code unknown"
    assert os.strerror(errno.EPERM) in _only_error(caplog)
    _RecordedPopen.instance.wait()


def test_an_error_of_the_wait_kills_the_chore_and_the_next_one_runs(monkeypatch, line):
    with monkeypatch.context() as patch:
        patch.setattr(ChoreProcess, "wait", _refuse)
        assert _run("import signal; signal.pause()", line).startswith("cannot wait (")
    assert _run("pass", line) == "ok"
    line[1].close()
    assert line[0].recv(1) == b""  # EOF: the first chore is gone


def _refuse_descriptors(monkeypatch):
    for owner, name in ((select, "kqueue"), (os, "eventfd")):
        if hasattr(owner, name):
            monkeypatch.setattr(owner, name, _refuse)


def test_a_start_that_fails_and_cannot_kill_the_chore_says_that_it_may_still_run(
    monkeypatch, line, caplog
):
    _refuse_descriptors(monkeypatch)
    monkeypatch.setattr(ChoreProcess, "_kill_group", _refuse)
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    assert _run(ANSWERS, line).startswith("cannot start (")
    assert "may still run" in _only_error(caplog)
    assert _child_answers(line[0])
    _RecordedPopen.instance.wait()


@pytest.mark.macos
def test_what_the_kill_after_a_failed_start_cannot_see_is_logged(monkeypatch, line, caplog):
    _refuse_descriptors(monkeypatch)
    assert _run("import signal; signal.pause()", line).startswith("cannot start (")
    assert "a child process is left" in _only_error(caplog)


@pytest.mark.parametrize(
    ("error", "reason"),
    [(OSError("boom"), "cannot wait (boom)"), (KeyboardInterrupt(), "the runner ends")],
)
def test_the_log_says_why_the_runner_kills_a_chore(monkeypatch, line, caplog, error, reason):
    def wait(self, timeout):
        raise error

    caplog.set_level(logging.INFO, logger=LOGGER.name)
    monkeypatch.setattr(ChoreProcess, "wait", wait)
    with suppress(KeyboardInterrupt):
        assert _run("import signal; signal.pause()", line) == reason
    assert caplog.messages == [f"The runner kills the chore: {reason}"]


@pytest.mark.parametrize(
    "names_the_chore",
    [pytest.param(True, marks=pytest.mark.macos), pytest.param(False, marks=pytest.mark.linux)],
)
def test_the_log_is_complete_before_the_runner_waits_for_a_chore_that_does_not_end(
    monkeypatch, line, caplog, names_the_chore
):
    """The kill does not reach the chore, which ends once the log has been read."""
    chore, logged = [], []

    def wait(self, timeout):
        chore.append(_pid_of_chore(line[0]))
        raise subprocess.TimeoutExpired("chore", timeout)

    def read_the_log():
        logged.extend(caplog.messages)
        line[0].sendall(b"y")

    caplog.set_level(logging.INFO, logger=LOGGER.name)
    monkeypatch.setattr(ChoreProcess, "wait", wait)
    monkeypatch.setattr(os, "killpg", lambda group, signum: None)
    if names_the_chore:
        monkeypatch.setattr(sys.modules[ChoreProcess.__module__], "_END_LIMIT", 0.0)
    before(monkeypatch, ChoreProcess, "finish", read_the_log)
    assert _run(LEAVES_NOTHING + "; os.read(1, 1)", line) == "timed out"
    expected = ["The runner kills the chore: timed out"]
    if names_the_chore:
        expected.append(f"These processes of the chore did not end after the kill: {chore[0]}")
    assert logged == expected
    assert caplog.messages == expected


# Descriptors ==========================================================================


@pytest.mark.parametrize(
    ("code", "timeout", "status"),
    [("pass", 60, "ok"), ("import signal; signal.pause()", 0, "timed out")],
)
def test_a_run_leaves_no_descriptor_and_no_thread(monkeypatch, line, code, timeout, status):
    """At the reap, a thread that still waits could wait for the next process with this ID."""
    descriptors, threads, at_reap = psutil.Process().num_fds(), threading.active_count(), []
    before(monkeypatch, os, "waitpid", lambda: at_reap.append(threading.active_count()))
    assert _run(code, line, timeout=timeout) == status
    assert psutil.Process().num_fds() == descriptors
    assert at_reap == [threads] and threading.active_count() == threads


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (socket, "socketpair"),
        pytest.param(select, "kqueue", marks=pytest.mark.macos),
        pytest.param(os, "eventfd", marks=pytest.mark.linux),
    ],
)
def test_a_chore_without_its_descriptors_cannot_start(monkeypatch, line, owner, name):
    def refuse(*args):
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    before = psutil.Process().num_fds()
    _RecordedPopen.instance = None
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    monkeypatch.setattr(owner, name, refuse)
    status = _run("import signal; signal.pause()", line, timeout=0)
    assert status.startswith("cannot start (")
    assert psutil.Process().num_fds() == before
    chore = _RecordedPopen.instance
    assert chore is None or chore.returncode is not None  # reaped


@pytest.mark.linux
def test_a_chore_without_its_thread_cannot_start(monkeypatch, line):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    descriptors = psutil.Process().num_fds()
    _RecordedPopen.instance = None
    monkeypatch.setattr(subprocess, "Popen", _RecordedPopen)
    monkeypatch.setattr(threading.Thread, "start", refuse)
    status = _run("import signal; signal.pause()", line, timeout=0)
    assert status == "cannot start (can't start new thread)"
    assert psutil.Process().num_fds() == descriptors
    assert _RecordedPopen.instance.returncode is not None  # reaped


@pytest.mark.linux
def test_a_chore_runs_on_a_kernel_without_pidfd_open(monkeypatch, line):
    def pidfd_open(*args):
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))

    monkeypatch.setattr(os, "pidfd_open", pidfd_open)
    assert _run("raise SystemExit(3)", line) == "exit 3"


def test_a_chore_inherits_no_descriptor_but_its_output(line):
    code = """
import os, sys
for fd in range(3, 256):
    try:
        os.fstat(fd)
    except OSError:
        continue
    sys.exit(fd)
"""
    assert _run(code, line) == "ok"


# Processes that one killpg of macOS misses =============================================

FORKS_WHEN_TOLD = """
import os, signal, subprocess, sys
os.write(1, b"%d\\n" % os.getpid())
os.read(1, 1)
subprocess.Popen([sys.executable, "-c", "import os; os.write(1, b'c'); os.write(1, os.read(1, 1))"])
signal.pause()
"""


@pytest.mark.macos
def test_a_child_that_the_kill_missed_is_gone_when_run_returns(monkeypatch, line):
    """The first killpg does what the real one does when the chore forks meanwhile."""
    real, missed = os.killpg, []

    def killpg(group, signum):
        if missed:
            return real(group, signum)
        missed.append(_pid_of_chore(line[0]))
        line[0].sendall(b"y")
        assert line[0].recv(1) == b"c"
        os.kill(missed[0], signum)

    monkeypatch.setattr(os, "killpg", killpg)
    assert _run(FORKS_WHEN_TOLD, line, timeout=0) == "timed out"
    assert missed
    line[1].close()
    line[0].setblocking(False)
    assert line[0].recv(1) == b""  # EOF. BlockingIOError: the child still has the socket


FORKS_AND_ENDS_WHEN_TOLD = FORKS_WHEN_TOLD.replace("signal.pause()", "os._exit(0)")


@pytest.mark.macos
def test_a_child_of_a_process_that_ended_after_the_list_is_killed(monkeypatch, line):
    """The chore is on the list, forks and ends. The killpg after it then finds nobody."""
    module = sys.modules[ChoreProcess.__module__]
    list_group, killpg = module._pids_in_group, os.killpg
    chore, missed = [], []

    def pids_in_group(group):
        listed = list_group(group)
        if not chore:
            chore.append(_pid_of_chore(line[0]))
            line[0].sendall(b"y")
            assert line[0].recv(1) == b"c"
            _until(chore[0], psutil.STATUS_ZOMBIE)
        return listed

    def miss(group, signum):
        if missed:
            return killpg(group, signum)
        missed.append(group)
        raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(module, "_pids_in_group", pids_in_group)
    monkeypatch.setattr(os, "killpg", miss)
    assert _run(FORKS_AND_ENDS_WHEN_TOLD, line, timeout=0) == "timed out"
    assert chore == missed
    line[1].close()
    assert not _child_answers(line[0])


def _has_ended(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def _kill_and_await(pids):
    for pid in pids:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    for pid in pids:
        while not _has_ended(pid):
            pass


def _named_in(caplog):
    """The PIDs in the only message, which is an error."""
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    return [int(pid) for pid in record.getMessage().rpartition(": ")[2].split(", ")]


@pytest.mark.macos
def test_a_process_that_does_not_end_is_named_and_not_awaited(monkeypatch, line, caplog):
    """The kill does not reach the child, as when it leaves the group and comes back."""
    child, chore = [], []

    def wait(self, timeout):
        chore.append(_pid_of_chore(line[0]))
        child.extend(process.pid for process in psutil.Process(chore[0]).children())
        raise subprocess.TimeoutExpired("chore", timeout)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    monkeypatch.setattr(os, "killpg", lambda group, signum: _kill_and_await(chore))
    monkeypatch.setattr(sys.modules[ChoreProcess.__module__], "_END_LIMIT", 0.0)
    assert _run(STAYS_WITH_A_CHILD, line) == "timed out"
    assert len(child) == 1
    assert _named_in(caplog) == child
    line[1].close()
    assert _child_answers(line[0])  # it lives, and this ends it


# One child stays. The other forks a grandchild when it gets SIGUSR1.
STAYS_WITH_A_CHILD_THAT_FORKS = """
import os, signal
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])
def answer():
    os.write(1, os.read(1, 1))
    os._exit(0)
stays = os.fork() or answer()
forks = os.fork()
if not forks:
    signal.sigwait([signal.SIGUSR1])
    if not os.fork():
        os.write(1, b"%d\\n" % os.getpid())
        answer()
    signal.pause()
for pid in (stays, forks):
    os.write(1, b"%d\\n" % pid)
signal.pause()
"""


@pytest.mark.macos
def test_a_child_that_the_kill_missed_is_killed_after_the_limit_too(monkeypatch, line, caplog):
    """One child never ends. The other forks during the first killpg, which misses the new one."""
    module, tree = sys.modules[ChoreProcess.__module__], []

    def wait(self, timeout):
        tree.extend([_pid_of_chore(line[0]), _pid_of_chore(line[0])])
        raise subprocess.TimeoutExpired("chore", timeout)

    def killpg(group, signum):
        reached = module._pids_in_group(group) - {tree[0]}
        if len(tree) == 2:
            os.kill(tree[1], signal.SIGUSR1)
            tree.append(_pid_of_chore(line[0]))
        _kill_and_await(reached)

    monkeypatch.setattr(ChoreProcess, "wait", wait)
    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(module, "_END_LIMIT", 0.0)
    assert _run(STAYS_WITH_A_CHILD_THAT_FORKS, line) == "timed out"
    stays, _, missed = tree
    assert _has_ended(missed)
    assert _named_in(caplog) == [stays]
    line[1].close()
    assert _child_answers(line[0])  # it lives, and this ends it


@pytest.mark.macos
def test_a_kill_without_a_descriptor_is_logged_and_the_next_chore_runs(monkeypatch, line, caplog):
    def refuse():
        raise OSError(errno.ENFILE, os.strerror(errno.ENFILE))

    real = ChoreProcess.wait

    def wait(self, timeout):
        _pid_of_chore(line[0])
        patch.setattr(select, "kqueue", refuse)
        return real(self, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(ChoreProcess, "wait", wait)
        assert _run(STAYS_WITH_A_CHILD, line, timeout=0) == "timed out"
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert os.strerror(errno.ENFILE) in record.getMessage()
    assert _run("pass", line) == "ok"
    line[1].close()
    assert not _child_answers(line[0])
