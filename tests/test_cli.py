import fcntl
import json
import os
import resource
import select
import signal
import subprocess
import sys
import textwrap
import time
from contextlib import suppress
from pathlib import Path
from typing import ClassVar

import pytest

from housekeeping import cli
from housekeeping.config import cache_dir, config_dir, state_dir

_SETRLIMIT = resource.setrlimit
FAKE_UV = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as f:
    f.write(json.dumps({{"args": args, "cache": os.environ.get("UV_CACHE_DIR")}}) + "\\n")
if args[:2] == ["cache", "prune"]:
    sys.exit(int(os.environ.get("FAKE_UV_PRUNE_EXIT", "0")))
if args[:2] == ["run", "--script"]:
    os.execv(sys.executable, [sys.executable, args[2]])
sys.exit(2)
"""


@pytest.fixture(autouse=True)
def restore_file_limit():
    """cli.main raises the soft file limit of the pytest process. Undo that after each test."""
    saved = resource.getrlimit(resource.RLIMIT_NOFILE)
    yield
    _SETRLIMIT(resource.RLIMIT_NOFILE, saved)  # a test may have patched resource.setrlimit


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake uv on PATH. It logs each call to uv.log and runs scripts with sys.executable."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "uv"
    fake.write_text(FAKE_UV)
    fake.chmod(0o755)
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


class _FakeTimeoutPopen(subprocess.Popen):
    """For a.py, wait(timeout) returns "expired" once the grandchild is ready: no wall time."""

    reader = -1
    timeouts: ClassVar[list] = []

    def wait(self, timeout=None):
        if timeout is not None and str(self.args[-1]).endswith("a.py"):
            type(self).timeouts.append(timeout)
            try:
                ready, _, _ = select.select([type(self).reader], [], [], 60)  # failure bound
                assert ready, "the grandchild never became ready"
                assert os.read(type(self).reader, 100) == b"x"
            except AssertionError:
                os.killpg(self.pid, signal.SIGKILL)  # leave no signal.pause() process behind
                raise
            raise subprocess.TimeoutExpired(self.args, timeout)
        return super().wait(timeout)


def test_timeout_kills_group_and_continues(env, monkeypatch):
    monkeypatch.setenv("HOUSEKEEPING_CHORE_TIMEOUT", "3")
    monkeypatch.setenv("ORDER", str(env / "order"))
    fifo = env / "fifo"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    monkeypatch.setenv("FIFO", str(fifo))
    _FakeTimeoutPopen.reader = reader
    _FakeTimeoutPopen.timeouts = []
    monkeypatch.setattr(subprocess, "Popen", _FakeTimeoutPopen)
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
    assert _FakeTimeoutPopen.timeouts == [3.0]
    assert (env / "order").read_text().split() == ["b"]
    assert "chore a.py: timed out" in log_text()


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
    code = "import sys; from housekeeping import cli; sys.exit(cli.main(['run']))"
    runner = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    try:
        # 60 s is the failure bound: a runner that waits for the descendant never exits.
        assert runner.wait(timeout=60) == 0
        assert (env / "order").read_text().split() == ["b"]
    finally:
        with suppress(ProcessLookupError):
            os.killpg(runner.pid, signal.SIGKILL)  # a stuck runner; chores have their own session
        runner.wait()
        with suppress(OSError, ProcessLookupError):  # the file is absent or complete
            os.kill(int((env / "pid").read_text()), signal.SIGKILL)


def test_busy_run_lock_exits_1(env, capfd):
    state_dir().mkdir(parents=True)
    fd = os.open(state_dir() / "run.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert cli.main(["run"]) == 1
    finally:
        os.close(fd)
    assert "another run is in progress" in capfd.readouterr().err


def test_busy_run_lock_leaves_log_unchanged(env):
    state_dir().mkdir(parents=True)
    (state_dir() / "housekeeping.log").write_text("old\n")
    fd = os.open(state_dir() / "run.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        cli.main(["run"])
    finally:
        os.close(fd)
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


def test_chore_cwd_stdin_and_group(env):
    chore(
        "a.py",
        """
        import json, os, sys
        info = {"cwd": os.getcwd(), "stdin": sys.stdin.read(), "group": os.getpgid(0) == os.getpid()}
        json.dump(info, open("out.json", "w"))
        """,
    )
    assert cli.main(["run"]) == 0
    info = json.loads((state_dir() / "out.json").read_text())
    assert os.path.realpath(info["cwd"]) == os.path.realpath(state_dir())
    assert info["stdin"] == ""
    assert info["group"]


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
def test_real_uv_runs_chore(tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(clone)], check=True)
    sha = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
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
            f'# housekeeping = {{ git = "file://{clone}", rev = "{sha}" }}\n'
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
    state.note = ("error", "some note")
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
    (env / "ro").chmod(0o500)
    config(f"log:\n  path: {env / 'ro' / 'h.log'}\n")
    try:
        assert cli.main(["run"]) == 1
    finally:
        (env / "ro").chmod(0o700)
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
    directory.chmod(0)
    try:
        assert cli.main(["run"]) == 1
    finally:
        directory.chmod(0o700)
    assert f"cannot list {directory}" in log_text()
    assert "ERROR" in log_text()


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
    state_dir().chmod(0o500)
    try:
        assert cli.main(["run"]) == 1
    finally:
        state_dir().chmod(0o700)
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
