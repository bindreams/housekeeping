import errno
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import conftest
import psutil
import pytest
from conftest import WINDOWS, on_data_volume

from housekeeping import platform
from housekeeping.inuse import InUseUnknown, in_use, used_paths

if not WINDOWS:
    from housekeeping.platform import _linux, _lsof, _macos
    from housekeeping.platform._common import Denials

ME = 0 if WINDOWS else os.getuid()  # Windows has no uids
NOT_ME = ME + 1
OWNER = psutil.Process().username()


@pytest.fixture
def held():
    """Start children that print `ready` when set up, then wait for stdin to close.

    A path goes to the child in `HK_PATH`, never in argv, so the cmdline rule
    cannot make a test pass.
    """
    children = []

    def start(code, *args, cwd=None, path=None, env=None, pass_fds=()):
        environ = {**os.environ, **(env or {})}
        if path is not None:
            environ["HK_PATH"] = str(path)
        child = subprocess.Popen(
            [sys.executable, "-c", code, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=environ,
            pass_fds=pass_fds,
        )
        children.append(child)
        assert child.stdout.readline().strip() == "ready"
        return child

    yield start
    for child in children:
        child.stdin.close()
        child.wait()


WAIT = "print('ready', flush=True); sys.stdin.read()"
OPEN = "import os, sys; f = open(os.environ['HK_PATH'])"
OPEN_DIR = "import os, sys; fd = os.open(os.environ['HK_PATH'], os.O_RDONLY | os.O_DIRECTORY)"


@pytest.mark.posix
def test_open_file_in_unit(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "data").write_text("x")
    other = tmp_path / "other"
    other.mkdir()
    held(f"{OPEN}; {WAIT}", path=unit / "data")
    paths = used_paths()
    assert in_use(unit, paths)
    assert not in_use(other, paths)


@pytest.mark.posix
def test_directory_fd_in_unit(tmp_path, held):
    unit = tmp_path / "unit"
    (unit / "sub").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    held(f"{OPEN_DIR}; {WAIT}", path=unit / "sub")
    paths = used_paths()
    assert in_use(unit, paths)
    assert not in_use(other, paths)


def test_cwd_in_unit(tmp_path, held):
    unit = tmp_path / "unit"
    (unit / "sub" / "deep").mkdir(parents=True)
    held(f"import sys; {WAIT}", cwd=unit / "sub" / "deep")
    paths = used_paths()
    assert in_use(unit, paths)
    assert in_use(unit / "sub", paths)


def test_path_argument_in_unit(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "tool").write_text("x")
    held(f"import sys; {WAIT}", str(unit / "tool"))
    assert in_use(unit, used_paths())


def test_missing_path_argument_ignored(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    held(f"import sys; {WAIT}", str(unit / "missing"))
    assert not in_use(unit, used_paths())


def test_unrelated_path_not_in_use(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    held(f"import sys; {WAIT}", cwd=tmp_path)
    assert not in_use(unit, used_paths())


MMAP_ONLY = """
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, ctypes.c_long]
fd = os.open(os.environ['HK_PATH'], os.O_RDONLY)
addr = libc.mmap(None, 4096, 1, 2, fd, 0)  # PROT_READ, MAP_PRIVATE
assert addr not in (None, ctypes.c_void_p(-1).value)
os.close(fd)  # only the mapping keeps the file
"""


@pytest.mark.posix  # Windows asks the files instead: holds_loaded_file
def test_mapped_file_exe_and_ancestors(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "blob").write_bytes(b"x" * 4096)
    held(f"{MMAP_ONLY}\n{WAIT}", path=unit / "blob")
    paths = used_paths()
    assert in_use(unit, paths)
    assert in_use(unit / "blob", paths)
    # A framework Python on macOS runs another file than sys.executable names.
    exe = os.path.realpath(psutil.Process().exe())
    assert exe in paths
    assert os.path.dirname(exe) in paths
    assert Path(exe).anchor in paths


def test_sibling_prefix_not_in_use(tmp_path, held):
    (tmp_path / "foo").mkdir()
    (tmp_path / "foobar").mkdir()
    held(f"import sys; {WAIT}", cwd=tmp_path / "foo")
    paths = used_paths()
    assert in_use(tmp_path / "foo", paths)
    assert not in_use(tmp_path / "foobar", paths)


def test_symlink_argument_not_resolved(tmp_path, held):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "python").write_text("x")
    unit = tmp_path / "unit"
    (unit / "bin").mkdir(parents=True)
    (unit / "bin" / "python").symlink_to(real / "python")
    held(f"import sys; {WAIT}", str(unit / "bin" / "python"))
    paths = used_paths()
    assert in_use(unit, paths)
    assert not in_use(real, paths)


def test_symlink_unit_checked_by_its_own_path(tmp_path, held):
    real = tmp_path / "real"
    real.mkdir()
    (real / "f").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(real)
    held(f"import sys; {WAIT}", str(real / "f"))
    paths = used_paths()
    assert in_use(real, paths)
    assert not in_use(link, paths)


def test_symlink_unit_in_use_through_its_own_path(tmp_path, held):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    held(f"import sys; {WAIT}", str(link))
    paths = used_paths()
    assert in_use(link, paths)
    assert not in_use(real, paths)


def ids(real=None, effective=None, saved=None):
    """psutil `uids()`. An id that is not given is this user's."""
    real, effective, saved = (ME if i is None else i for i in (real, effective, saved))
    return SimpleNamespace(real=real, effective=effective, saved=saved)


class FakeProc:
    def __init__(self, **values):
        self.pid = values.pop("pid", -1)
        self.values = {
            "uids": ids(),
            "username": OWNER,
            "cmdline": [],
            "status": psutil.STATUS_RUNNING,
            "create_time": 0.0,
            **values,
        }

    def __getattr__(self, name):
        def call(*args, **kwargs):
            value = self.values.get(name, "" if name in ("exe", "cwd") else [])
            if isinstance(value, Exception):
                raise value
            return value

        return call


def fake_processes(monkeypatch, *procs):
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter(procs))


def test_vanishing_and_zombie_processes_skipped(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("x")
    gone = psutil.NoSuchProcess(1)
    zombie = psutil.ZombieProcess(2)
    fake_processes(
        monkeypatch,
        FakeProc(uids=gone, username=gone),
        FakeProc(uids=zombie, username=zombie),
        FakeProc(cmdline=gone, cwd=gone, exe=gone, open_files=zombie, memory_maps=zombie),
        FakeProc(cmdline=["tool", str(unit / "f")]),
    )
    assert in_use(unit, used_paths())


@pytest.mark.linux
def test_access_denied_process_skipped_and_logged(tmp_path, monkeypatch, capsys):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("x")
    denied = psutil.AccessDenied(3)
    fake_processes(
        monkeypatch,
        FakeProc(pid=30, uids=denied),
        FakeProc(
            pid=31, cmdline=denied, cwd=denied, exe=denied, open_files=denied, memory_maps=denied
        ),
        FakeProc(pid=32, cmdline=["tool", str(unit / "f")], open_files=denied),
    )
    without_proc_fds(monkeypatch)
    assert in_use(unit, used_paths())
    lines = blind_lines(capsys)
    assert len(lines) == 3
    assert "process 31 " in lines[0] and "process 32 (tool)" in lines[1]
    assert "1 processes" in lines[2]  # the one whose user is not known


# A process that denies access to its open files, on Linux -----

LINUX_SOURCES = ["open_files", "memory_maps", "cwd", "exe"]


def blind_lines(capsys) -> list[str]:
    err = capsys.readouterr().err
    return [line for line in err.splitlines() if "cannot see" in line]


def without_proc_fds(monkeypatch):
    monkeypatch.setattr(_linux, "_proc_fd_paths", lambda pid, **_: set())


@pytest.mark.linux
@pytest.mark.parametrize("source", LINUX_SOURCES)
def test_linux_process_that_denies_a_psutil_source_is_logged(monkeypatch, capsys, source):
    denied = psutil.AccessDenied(4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, name="ssh-agent", **{source: denied}))
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert line.startswith("INFO: ")
    assert "process 4242 (ssh-agent)" in line


def fake_fd_dir(monkeypatch, listdir_code=None, readlink_code=None):
    """Make the fd directory of process 4242 deny `listdir`, or one of its fd links deny `readlink`."""
    real_listdir, real_readlink = os.listdir, os.readlink

    def listdir(path):
        if path == "/proc/4242/fd":
            if listdir_code:
                raise OSError(listdir_code, os.strerror(listdir_code), path)
            return ["3"]
        return real_listdir(path)

    def readlink(path, *args, **kwargs):
        if path == "/proc/4242/fd/3":
            raise OSError(readlink_code, os.strerror(readlink_code), path)
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "readlink", readlink)


@pytest.mark.linux
@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM])
def test_linux_process_with_a_denied_fd_directory_is_logged(monkeypatch, capsys, code):
    fake_processes(monkeypatch, FakeProc(pid=4242, name="ssh-agent"))
    fake_fd_dir(monkeypatch, listdir_code=code)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (ssh-agent)" in line


@pytest.mark.linux
@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM])
def test_linux_process_with_a_denied_fd_link_is_logged(monkeypatch, capsys, code):
    fake_processes(monkeypatch, FakeProc(pid=4242, name="ssh-agent"))
    fake_fd_dir(monkeypatch, readlink_code=code)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (ssh-agent)" in line


@pytest.mark.linux
def test_linux_process_that_denies_everything_gets_one_line(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    fake_processes(
        monkeypatch,
        FakeProc(pid=4242, open_files=denied, memory_maps=denied, cwd=denied, exe=denied),
    )
    fake_fd_dir(monkeypatch, listdir_code=errno.EACCES)
    used_paths()
    assert len(blind_lines(capsys)) == 1


@pytest.mark.linux
def test_each_call_logs_a_denied_process_again(monkeypatch, capsys):
    fake_processes(monkeypatch, FakeProc(pid=4242, cwd=psutil.AccessDenied(4242)))
    without_proc_fds(monkeypatch)
    used_paths()
    assert len(blind_lines(capsys)) == 1
    fake_processes(monkeypatch, FakeProc(pid=4242, cwd=psutil.AccessDenied(4242)))
    used_paths()
    assert len(blind_lines(capsys)) == 1


@pytest.mark.linux
def test_each_denied_process_gets_its_own_line(monkeypatch, capsys):
    denied = psutil.AccessDenied(1)
    fake_processes(
        monkeypatch,
        FakeProc(pid=11, cwd=denied),
        FakeProc(pid=12, exe=denied),
        FakeProc(pid=13),
    )
    without_proc_fds(monkeypatch)
    used_paths()
    lines = blind_lines(capsys)
    assert len(lines) == 2
    assert "process 11 " in lines[0] and "process 12 " in lines[1]


@pytest.mark.linux
def test_linux_program_is_used_when_the_name_is_denied(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    cmdline = ["/usr/bin/ssh-agent", "--token", "secret"]
    fake_processes(monkeypatch, FakeProc(pid=4242, name=denied, cmdline=cmdline, cwd=denied))
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (/usr/bin/ssh-agent)" in line
    assert "secret" not in line  # arguments can hold secrets


@pytest.mark.linux
def test_linux_name_is_used_when_the_command_line_is_denied(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, cmdline=denied, name="ssh-agent", cwd=denied))
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (ssh-agent)" in line


@pytest.mark.linux
def test_linux_line_says_when_the_command_is_denied_too(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, cmdline=denied, name=denied, cwd=denied))
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (command not readable)" in line


@pytest.mark.linux
def test_linux_process_that_is_gone_is_not_logged(monkeypatch, capsys):
    gone = psutil.NoSuchProcess(4242)
    fake_processes(
        monkeypatch,
        FakeProc(pid=4242, open_files=gone, memory_maps=gone, cwd=gone, exe=gone),
    )
    fake_fd_dir(monkeypatch, listdir_code=errno.ENOENT)
    used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.linux
def test_linux_process_that_shows_everything_is_not_logged(monkeypatch, capsys):
    fake_processes(monkeypatch, FakeProc(pid=4242, cwd="/", exe="/bin/sh"))
    without_proc_fds(monkeypatch)
    used_paths()
    assert blind_lines(capsys) == []


NOT_DUMPABLE = """
import ctypes, os, sys
ready, release = int(sys.argv[1]), int(sys.argv[2])
PR_SET_DUMPABLE = 4
assert ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
f = open(os.environ['HK_PATH'])
os.write(ready, b'r')
os.read(release, 1)  # returns at EOF, when the test closes its end
"""


@pytest.mark.linux
def test_linux_not_dumpable_process_of_this_user_is_skipped_and_logged(tmp_path, capsys):
    """The kernel really denies /proc/<pid>/fd of this child, so this runs only on Linux."""
    held_file = tmp_path / "held"
    held_file.write_text("x")
    ready_read, ready_write = os.pipe()
    release_read, release_write = os.pipe()
    child = subprocess.Popen(
        [sys.executable, "-c", NOT_DUMPABLE, str(ready_write), str(release_read)],
        env={**os.environ, "HK_PATH": str(held_file)},
        pass_fds=(ready_write, release_read),
    )
    os.close(ready_write)
    os.close(release_read)
    try:
        assert os.read(ready_read, 1) == b"r"
        paths = used_paths()
    finally:
        os.close(release_write)
        child.wait()
        os.close(ready_read)
    assert not in_use(held_file, paths)
    [line] = [line for line in blind_lines(capsys) if f"process {child.pid} (" in line]
    assert "The process denies access." in line


# A process that lsof leaves out, on macOS -----


def lsof_lists(tmp_path, monkeypatch, *pids: int):
    """Make lsof list this process and `pids`."""
    quoted = " ".join(f"'p{pid}'" for pid in (os.getpid(), *pids))
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, f"printf '%s\\n' {quoted}")))


@pytest.mark.posix
def test_lsof_pids_are_returned(tmp_path, monkeypatch):
    lsof_lists(tmp_path, monkeypatch, 7, 8)
    assert _lsof.paths()[1] == {os.getpid(), 7, 8}


@pytest.mark.macos  # canonical() binds the macOS libc for the absolute argument
def test_process_that_lsof_does_not_list_is_logged(tmp_path, monkeypatch, capsys):
    lsof_lists(tmp_path, monkeypatch, 7)
    fake_processes(
        monkeypatch,
        FakeProc(pid=7, cmdline=["listed"]),
        FakeProc(pid=4242, name="login", cmdline=["/usr/bin/login", "-fp", "anna"]),
    )
    _macos.used_paths()
    [line] = blind_lines(capsys)
    assert line.startswith("INFO: ")
    assert "process 4242 (login)" in line
    assert "lsof" in line
    assert "anna" not in line  # arguments can hold secrets


@pytest.mark.posix
def test_process_that_lsof_does_not_list_gets_one_line_per_call(tmp_path, monkeypatch, capsys):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, cmdline=["login"]))
    _macos.used_paths()
    assert len(blind_lines(capsys)) == 1
    fake_processes(monkeypatch, FakeProc(pid=4242, cmdline=["login"]))
    _macos.used_paths()
    assert len(blind_lines(capsys)) == 1


@pytest.mark.posix
@pytest.mark.parametrize(
    "gone", [psutil.NoSuchProcess(4242), psutil.ZombieProcess(4242)], ids=["exited", "zombie"]
)
def test_process_that_exited_before_the_check_is_not_logged(tmp_path, monkeypatch, capsys, gone):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, status=gone))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_process_that_started_after_lsof_is_not_logged(tmp_path, monkeypatch, capsys):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, create_time=time.time() + 3600))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_process_with_a_denied_start_time_that_lsof_does_not_list_is_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(
        monkeypatch, FakeProc(pid=4242, create_time=psutil.AccessDenied(4242), name="login")
    )
    _macos.used_paths()
    assert len(blind_lines(capsys)) == 1


@pytest.mark.posix
def test_zombie_that_lsof_does_not_list_is_not_logged(tmp_path, monkeypatch, capsys):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, status=psutil.STATUS_ZOMBIE))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_process_with_a_denied_status_that_lsof_does_not_list_is_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, status=psutil.AccessDenied(4242), name="login"))
    _macos.used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (login)" in line


@pytest.mark.posix
def test_process_of_another_user_that_lsof_does_not_list_is_not_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch)
    foreign = ids(NOT_ME, NOT_ME, NOT_ME)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=foreign))
    _macos.used_paths()
    assert blind_lines(capsys) == []


# A process that acts as this user without the real uid, and a process whose uids are denied -----

ACTING = [
    pytest.param(ids(real=NOT_ME), id="effective-and-saved"),
    pytest.param(ids(real=NOT_ME, effective=NOT_ME), id="saved"),
    pytest.param(ids(real=NOT_ME, saved=NOT_ME), id="effective"),
    pytest.param(ids(effective=NOT_ME, saved=NOT_ME), id="real"),
]


@pytest.mark.linux
@pytest.mark.parametrize("uids", ACTING)
def test_linux_process_that_acts_as_the_user_is_logged_when_it_denies_access(
    monkeypatch, capsys, uids
):
    fake_processes(
        monkeypatch, FakeProc(pid=4242, name="helper", uids=uids, cwd=psutil.AccessDenied(4242))
    )
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (helper)" in line


@pytest.mark.linux
@pytest.mark.parametrize("uids", ACTING)
def test_linux_process_that_acts_as_the_user_is_read(tmp_path, monkeypatch, capsys, uids):
    unit = tmp_path / "unit"
    unit.mkdir()
    fake_processes(monkeypatch, FakeProc(uids=uids, cwd=str(unit)))
    without_proc_fds(monkeypatch)
    assert in_use(unit, used_paths())
    assert blind_lines(capsys) == []


@pytest.mark.linux
def test_linux_process_of_another_user_is_not_read_or_logged(tmp_path, monkeypatch, capsys):
    unit = tmp_path / "unit"
    unit.mkdir()
    foreign = ids(NOT_ME, NOT_ME, NOT_ME)
    denied = psutil.AccessDenied(4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=foreign, cwd=denied, cmdline=[str(unit)]))
    without_proc_fds(monkeypatch)
    assert not in_use(unit, used_paths())
    assert blind_lines(capsys) == []


@pytest.mark.linux
def test_linux_processes_with_denied_uids_share_one_line(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    fake_processes(
        monkeypatch,
        *(FakeProc(pid=pid, name="helper", uids=denied) for pid in (41, 42)),
        FakeProc(pid=43, name="agent", uids=denied),
        FakeProc(pid=44, name="mine", cwd=denied),
    )
    without_proc_fds(monkeypatch)
    used_paths()
    mine, others = blind_lines(capsys)
    assert "process 44 (mine)" in mine
    assert "3 processes" in others and others.endswith(": agent, helper")


@pytest.mark.linux
def test_linux_process_with_denied_uids_and_denied_files_gets_one_line(monkeypatch, capsys):
    denied = psutil.AccessDenied(4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=denied, cwd=denied, exe=denied))
    without_proc_fds(monkeypatch)
    used_paths()
    assert len(blind_lines(capsys)) == 1


@pytest.mark.linux
def test_linux_process_with_denied_uids_and_readable_files_is_read(tmp_path, monkeypatch, capsys):
    unit = tmp_path / "unit"
    unit.mkdir()
    fake_processes(monkeypatch, FakeProc(uids=psutil.AccessDenied(4242), cwd=str(unit)))
    without_proc_fds(monkeypatch)
    assert in_use(unit, used_paths())


@pytest.mark.parametrize(
    "gone", [psutil.NoSuchProcess(4242), psutil.ZombieProcess(4242)], ids=["exited", "zombie"]
)
@pytest.mark.linux
def test_linux_process_that_is_gone_when_its_uids_are_read_is_not_logged(monkeypatch, capsys, gone):
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=gone))
    without_proc_fds(monkeypatch)
    used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_macos_process_whose_effective_user_is_this_user_and_lsof_lists_is_not_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch, 4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=ids(real=NOT_ME)))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
@pytest.mark.parametrize(
    "uids",
    [
        pytest.param(ids(effective=NOT_ME), id="setuid-root"),
        pytest.param(ids(NOT_ME, NOT_ME), id="saved"),
        pytest.param(ids(real=NOT_ME), id="effective"),
    ],
)
def test_macos_process_that_acts_as_the_user_and_lsof_does_not_list_is_logged(
    tmp_path, monkeypatch, capsys, uids
):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, name="login", uids=uids))
    _macos.used_paths()
    [line] = blind_lines(capsys)
    assert "process 4242 (login)" in line


@pytest.mark.posix
def test_macos_process_of_another_user_that_lsof_does_not_list_is_not_logged_by_any_id(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=ids(NOT_ME, NOT_ME, NOT_ME)))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_macos_process_with_denied_uids_that_lsof_does_not_list_is_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch)
    denied = psutil.AccessDenied(4242)
    fake_processes(
        monkeypatch, *(FakeProc(pid=pid, name="login", uids=denied) for pid in (4242, 4243))
    )
    _macos.used_paths()
    [line] = blind_lines(capsys)
    assert "2 processes" in line and line.endswith(": login")


@pytest.mark.posix
def test_macos_process_with_denied_uids_that_lsof_lists_is_not_logged(
    tmp_path, monkeypatch, capsys
):
    lsof_lists(tmp_path, monkeypatch, 4242)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=psutil.AccessDenied(4242)))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
@pytest.mark.parametrize(
    "gone", [psutil.NoSuchProcess(4242), psutil.ZombieProcess(4242)], ids=["exited", "zombie"]
)
def test_macos_process_that_is_gone_when_its_uids_are_read_is_not_logged(
    tmp_path, monkeypatch, capsys, gone
):
    lsof_lists(tmp_path, monkeypatch)
    fake_processes(monkeypatch, FakeProc(pid=4242, uids=gone))
    _macos.used_paths()
    assert blind_lines(capsys) == []


@pytest.mark.posix
def test_other_users_processes_ignored(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    unit.mkdir()
    foreign = ids(NOT_ME, NOT_ME, NOT_ME)
    fake_processes(monkeypatch, FakeProc(uids=foreign, cmdline=["tool", str(unit)]))
    assert not in_use(unit, used_paths())


@pytest.mark.linux
def test_linux_sources_come_from_psutil(tmp_path, monkeypatch):
    dirs = {name: tmp_path / name for name in ("a", "b", "c", "d")}
    for path in dirs.values():
        path.mkdir()
        (path / "f").write_text("x")
    fake_processes(
        monkeypatch,
        FakeProc(
            open_files=[SimpleNamespace(path=str(dirs["a"] / "f"))],
            memory_maps=[
                SimpleNamespace(path=str(dirs["b"] / "f")),
                SimpleNamespace(path="[heap]"),
            ],
            cwd=str(dirs["c"]),
            exe=str(dirs["d"] / "f"),
        ),
    )
    paths = used_paths()
    assert all(in_use(path, paths) for path in dirs.values())
    assert not any(p.startswith("[") for p in paths)


def fake_lsof(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "lsof"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    return script


@pytest.mark.posix
def test_lsof_without_own_pid_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, "echo p1; echo n/x")))
    with pytest.raises(InUseUnknown, match="did not list this process"):
        _lsof.paths()


@pytest.mark.posix
def test_lsof_non_zero_exit_with_a_full_looking_listing_raises(tmp_path, monkeypatch):
    body = f"echo p{os.getpid()}; echo n/a/b; echo 'lsof: killed' >&2; exit 1"
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    with pytest.raises(InUseUnknown, match="exit.*1.*lsof: killed"):
        _lsof.paths()


@pytest.mark.posix
def test_lsof_empty_output_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, "exit 0")))
    with pytest.raises(InUseUnknown):
        _lsof.paths()


@pytest.mark.posix
def test_lsof_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(_lsof, "_LSOF", str(tmp_path / "no-such-lsof"))
    with pytest.raises(InUseUnknown):
        _lsof.paths()


@pytest.mark.posix
def test_lsof_names_are_filtered(tmp_path, monkeypatch):
    body = f"echo p{os.getpid()}; echo n/a/b; echo 'n*:80'; echo 'n->0xabc'"
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    assert _lsof.paths()[0] == {"/a/b"}


@pytest.mark.posix
def test_lsof_does_not_inherit_stdin(tmp_path, monkeypatch):
    body = f"printf 'p{os.getpid()}\\nn/%s\\n' \"$(cat)\""
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    with conftest.stdin_with(b"from-the-parent"):
        assert "/from-the-parent" not in _lsof.paths()[0]


@pytest.mark.posix
def test_lsof_gets_utf8_locale(tmp_path, monkeypatch):
    body = f"printf 'p{os.getpid()}\\nn/%s\\n' \"$LC_ALL\""
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    monkeypatch.setenv("LC_ALL", "C")
    assert "/en_US.UTF-8" in _lsof.paths()[0]


def lsof_names(tmp_path, monkeypatch, raw: str) -> set[str]:
    """Names parsed from a fake lsof that prints `raw` as one name field."""
    body = f"printf '%s\\n' 'p{os.getpid()}' 'n{raw}'"
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    return _lsof.paths()[0]


@pytest.mark.posix
@pytest.mark.parametrize(
    ("raw", "decoded"),
    [
        (r"/a\nb", "/a\nb"),
        (r"/a\tb", "/a\tb"),
        (r"/a\bb", "/a\bb"),
        (r"/a\fb", "/a\fb"),
        (r"/a\rb", "/a\rb"),
        (r"/a\\b", "/a\\b"),
        (r"/a\xc3\xa9", "/a\u00e9"),
        (r"/a\xff", "/a\udcff"),
    ],
)
def test_lsof_backslash_escapes_always_decoded(tmp_path, monkeypatch, raw, decoded):
    assert lsof_names(tmp_path, monkeypatch, raw) == {decoded}


@pytest.mark.posix
@pytest.mark.parametrize(
    ("raw", "decoded"),
    [(r"/a^Ab", "/a\x01b"), (r"/a^[b", "/a\x1bb"), (r"/a^?b", "/a\x7fb")],
)
def test_lsof_caret_is_ambiguous_so_both_forms_stay(tmp_path, monkeypatch, raw, decoded):
    assert lsof_names(tmp_path, monkeypatch, raw) == {raw, decoded}


@pytest.mark.posix
def test_lsof_mixed_caret_and_backslash_name(tmp_path, monkeypatch):
    names = lsof_names(tmp_path, monkeypatch, r"/u^Ax\ty")
    assert names == {"/u^Ax\ty", "/u\x01x\ty"}


@pytest.mark.posix
@pytest.mark.parametrize(
    ("raw", "true_name"),
    [
        (r"a^\tb", "a^\tb"),  # `^`, TAB: a kept caret must not swallow the backslash
        (r"a^\\b", "a^\\b"),  # `^`, `\`, `b`
        (r"a^^Ab", "a^\x01b"),  # `^`, 0x01: a kept caret must not swallow the next caret
    ],
)
def test_lsof_kept_caret_lexes_the_next_character_again(tmp_path, monkeypatch, raw, true_name):
    (tmp_path / true_name).write_text("x")
    assert str(tmp_path / true_name) in lsof_names(tmp_path, monkeypatch, f"{tmp_path}/{raw}")


@pytest.mark.posix
def test_lsof_many_carets_in_a_name_that_does_not_exist_give_kept_and_decoded(
    tmp_path, monkeypatch
):
    raw = "/nowhere/" + "^A" * 5 + r"\t"
    kept, decoded = "/nowhere/" + "^A" * 5 + "\t", "/nowhere/" + "\x01" * 5 + "\t"
    assert lsof_names(tmp_path, monkeypatch, raw) == {kept, decoded}
    assert lsof_names(tmp_path, monkeypatch, "/nowhere/" + "^A" * 4) == {
        "/nowhere/" + "^A" * 4,
        "/nowhere/" + "\x01" * 4,
    }


@pytest.mark.posix
@pytest.mark.parametrize("pairs", [4, 20])
def test_lsof_name_with_many_carets_is_found_by_its_mixed_reading(tmp_path, monkeypatch, pairs):
    target = tmp_path / ("^A\x01" * pairs)  # lsof prints "^A" for a literal "^A" and for \x01
    target.write_text("x")
    names = lsof_names(tmp_path, monkeypatch, f"{tmp_path}/" + "^A^A" * pairs)
    assert str(target) in names


@pytest.mark.posix
def test_lsof_mixed_readings_are_found_in_every_component(tmp_path, monkeypatch):
    unit = tmp_path / ("^A\x01" * 4)
    target = unit / ("^B\x02" * 4)
    unit.mkdir()
    target.write_text("x")
    raw = f"{tmp_path}/" + "^A^A" * 4 + "/" + "^B^B" * 4
    assert str(target) in lsof_names(tmp_path, monkeypatch, raw)


@pytest.mark.posix
def test_lsof_deleted_file_in_a_directory_with_a_mixed_reading_keeps_the_directory(
    tmp_path, monkeypatch
):
    unit = tmp_path / ("^A\x01" * 4)
    unit.mkdir()
    names = lsof_names(tmp_path, monkeypatch, f"{tmp_path}/" + "^A^A" * 4 + "/gone^Ab")
    assert any(unit in Path(name).parents for name in names)


@pytest.mark.posix
def test_lsof_name_under_a_directory_that_cannot_be_listed_makes_the_check_unknown(
    tmp_path, monkeypatch
):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o100)
    try:
        with pytest.raises(InUseUnknown):
            lsof_names(tmp_path, monkeypatch, f"{locked}/a^Ab")
    finally:
        locked.chmod(0o755)


@pytest.mark.macos
def test_non_ascii_path_without_lang(tmp_path, held, monkeypatch):
    unit = tmp_path / "ünït-日本"
    unit.mkdir()
    (unit / "データ").write_text("x")
    for name in ("LANG", "LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(name, raising=False)
    held(f"{OPEN}; {WAIT}", path=unit / "データ", env={"PYTHONUTF8": "1"})
    assert in_use(unit, used_paths())


@pytest.mark.macos
@pytest.mark.parametrize(
    ("on_disk", "spelled"),
    [
        ("CaseDir", "casedir"),
        ("casedir", "CASEDIR"),
        ("été", "été"),
    ],
)
def test_other_spelling_of_a_path_matches(tmp_path, held, on_disk, spelled):
    unit = tmp_path / on_disk
    unit.mkdir()
    (unit / "f").write_text("x")
    assert (tmp_path / spelled / "f").exists()  # the volume ignores case and normalization
    held(f"{OPEN}; {WAIT}", path=tmp_path / spelled / "f", env={"PYTHONUTF8": "1"})
    paths = used_paths()
    assert in_use(unit, paths)
    assert in_use(tmp_path / spelled, paths)


@pytest.mark.macos
def test_a_unit_spelled_by_the_data_volume_is_in_use(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("x")
    held(f"{OPEN}; {WAIT}", path=unit / "f")
    paths = used_paths()
    assert in_use(on_data_volume(unit), paths) and in_use(on_data_volume(unit / "f"), paths)


@pytest.mark.macos
@pytest.mark.parametrize("name", ["", "Dir", "Dir/one", "Dir/two", "Dir/Sub/one", "link"])
def test_canonical_of_a_path_spelled_by_the_data_volume_is_the_plain_path(tmp_path, name):
    (tmp_path / "Dir" / "Sub").mkdir(parents=True)
    one = tmp_path / "Dir" / "one"
    one.write_text("x")
    os.link(one, tmp_path / "Dir" / "two")
    os.link(one, tmp_path / "Dir" / "Sub" / "one")
    (tmp_path / "link").symlink_to(on_data_volume(one))
    plain = os.path.join(os.path.realpath(tmp_path), name).rstrip("/")
    for spelled in (on_data_volume(tmp_path) / name, on_data_volume(tmp_path) / name.lower()):
        assert platform.canonical(str(spelled)) == platform.canonical(plain) == plain


@pytest.mark.macos
@pytest.mark.parametrize("name", ["missing", "d/" * 600])
def test_canonical_of_what_has_no_real_path_stays_as_it_is_spelled(tmp_path, name):
    spelled = os.path.normpath(on_data_volume(tmp_path) / name)
    assert platform.canonical(spelled) == spelled


@pytest.mark.macos
def test_other_spelling_of_an_argument_matches(tmp_path, held):
    unit = tmp_path / "CaseDir"
    unit.mkdir()
    (unit / "f").write_text("x")
    held(f"import sys; {WAIT}", str(tmp_path / "casedir" / "f"))
    assert in_use(unit, used_paths())


@pytest.mark.linux
def test_linux_fd_links_are_used(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    unit.mkdir()
    fake_processes(monkeypatch, FakeProc(pid=42))
    monkeypatch.setattr(
        _linux, "_proc_fd_paths", lambda pid, **_: {str(unit)} if pid == 42 else set()
    )
    assert in_use(unit, used_paths())


@pytest.mark.posix
def test_proc_fd_targets(tmp_path):
    root = tmp_path / "proc"
    fd = root / "7" / "fd"
    fd.mkdir(parents=True)
    (fd / "3").symlink_to("/some/dir")
    (fd / "4").symlink_to("socket:[1234]")
    (fd / "5").symlink_to("/gone/file (deleted)")
    assert _linux._proc_fd_paths(7, str(root)) == {
        "/some/dir",
        "/gone/file",
        "/gone/file (deleted)",
    }
    assert _linux._proc_fd_paths(8, str(root)) == set()


def readlink_fails(monkeypatch, fd: str, code: int):
    """Make `os.readlink` fail with `code` for the fd link named `fd`."""
    real = os.readlink

    def readlink(path, *args, **kwargs):
        if os.path.basename(path) == fd:
            raise OSError(code, os.strerror(code), path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)


def fake_proc_fds(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    fd = root / "7" / "fd"
    fd.mkdir(parents=True)
    (fd / "3").symlink_to("/some/dir")
    (fd / "4").symlink_to("/another/dir")
    return root


@pytest.mark.posix
def test_proc_fd_with_a_path_longer_than_path_max_makes_the_check_unknown(tmp_path, monkeypatch):
    root = fake_proc_fds(tmp_path)
    readlink_fails(monkeypatch, "4", errno.ENAMETOOLONG)  # what the kernel gives for such an fd
    with pytest.raises(InUseUnknown):
        _linux._proc_fd_paths(7, str(root))


@pytest.mark.posix
@pytest.mark.parametrize("code", [errno.EIO, errno.ENOMEM, errno.ELOOP])
def test_proc_fd_that_cannot_be_read_makes_the_check_unknown(tmp_path, monkeypatch, code):
    root = fake_proc_fds(tmp_path)
    readlink_fails(monkeypatch, "4", code)
    with pytest.raises(InUseUnknown):
        _linux._proc_fd_paths(7, str(root))


@pytest.mark.posix
@pytest.mark.parametrize("code", [errno.ENOENT, errno.ESRCH])
def test_proc_fd_that_is_gone_is_not_open(tmp_path, monkeypatch, code):
    root = fake_proc_fds(tmp_path)
    readlink_fails(monkeypatch, "4", code)
    denied = Denials()
    assert _linux._proc_fd_paths(7, str(root), denied=denied) == {"/some/dir"}
    assert denied == Denials()


@pytest.mark.posix
@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM])
def test_proc_fd_of_a_denied_process_is_skipped_like_psutil_access_denied(
    tmp_path, monkeypatch, code
):
    root = fake_proc_fds(tmp_path)
    readlink_fails(monkeypatch, "4", code)
    denied = Denials()
    assert _linux._proc_fd_paths(7, str(root), denied=denied) == {"/some/dir"}
    assert denied == Denials(sources=True)


@pytest.mark.posix
@pytest.mark.parametrize("code", [errno.ENOENT, errno.ESRCH, errno.EACCES, errno.EPERM])
def test_proc_fd_directory_that_is_gone_or_denied_is_skipped(tmp_path, monkeypatch, code):
    def listdir(path):
        raise OSError(code, os.strerror(code), path)

    monkeypatch.setattr(os, "listdir", listdir)
    denied = Denials()
    assert _linux._proc_fd_paths(7, str(tmp_path), denied=denied) == set()
    assert denied == Denials(sources=code in (errno.EACCES, errno.EPERM))


@pytest.mark.posix
def test_proc_fd_directory_that_cannot_be_listed_makes_the_check_unknown(tmp_path, monkeypatch):
    def listdir(path):
        raise OSError(errno.EIO, os.strerror(errno.EIO), path)

    monkeypatch.setattr(os, "listdir", listdir)
    with pytest.raises(InUseUnknown):
        _linux._proc_fd_paths(7, str(tmp_path))


@pytest.mark.linux
@pytest.mark.parametrize("method", ["cwd", "exe"])
def test_psutil_path_longer_than_path_max_makes_the_check_unknown(monkeypatch, method):
    too_long = OSError(errno.ENAMETOOLONG, "File name too long")  # psutil lets this through
    fake_processes(monkeypatch, FakeProc(**{method: too_long}))
    monkeypatch.setattr(_linux, "_proc_fd_paths", lambda pid, **_: set())
    with pytest.raises(InUseUnknown):
        used_paths()


@pytest.mark.linux
def test_psutil_memory_map_longer_than_path_max_is_kept(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    unit.mkdir()
    too_long = f"{unit}/{'d' * 5000}/blob"  # the kernel prints such a map in full
    fake_processes(monkeypatch, FakeProc(memory_maps=[SimpleNamespace(path=too_long)]))
    monkeypatch.setattr(_linux, "_proc_fd_paths", lambda pid, **_: set())
    paths = used_paths()
    assert too_long in paths
    assert in_use(unit, paths)


@pytest.mark.posix
def test_dotdot_after_symlink_resolves_through_the_link(tmp_path, held):
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    (real / "f").write_text("x")
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "link").symlink_to(real / "sub")
    held(f"import sys; {WAIT}", f"{tmp_path}/x/link/../f")
    paths = used_paths()
    assert in_use(real, paths)
    assert not in_use(tmp_path / "x", paths)


@pytest.mark.macos
def test_unreadable_directory_in_another_case(tmp_path, held):
    unit = tmp_path / "Unread"
    unit.mkdir()
    (unit / "f").write_text("x")
    unit.chmod(0o300)  # search without read
    try:
        held(f"import sys; {WAIT}", str(tmp_path / "UNREAD" / "f"))
        assert in_use(unit, used_paths())
        assert in_use(tmp_path / "UNREAD", used_paths())
    finally:
        unit.chmod(0o700)


@pytest.mark.macos
@pytest.mark.parametrize(
    ("on_disk", "spelled"),
    [
        ("lnk", "LNK"),
        ("LNK", "lnk"),
        ("été", "été"),
        ("été", "été"),
    ],
)
def test_symlink_unit_other_spelling_of_its_own_name(tmp_path, held, on_disk, spelled):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / on_disk).symlink_to(real)
    assert os.path.lexists(tmp_path / spelled)  # the volume ignores case and normalization
    held(f"import sys; {WAIT}", str(tmp_path / spelled))
    paths = used_paths()
    assert in_use(tmp_path / on_disk, paths)
    assert in_use(tmp_path / spelled, paths)
    assert not in_use(real, paths)


def test_path_longer_than_path_max_is_not_in_use_and_does_not_raise(tmp_path, monkeypatch):
    too_long = f"{tmp_path}/{'d' * 2000}"
    fake_processes(monkeypatch, FakeProc(cmdline=["tool", too_long]))
    paths = used_paths()
    assert not in_use(Path(too_long), paths)
    assert too_long not in paths


@pytest.mark.macos
def test_file_held_deeper_than_maxpathlen_makes_the_check_unknown(tmp_path, held):
    unit = tmp_path / "unit"
    unit.mkdir()
    fd = os.open(unit, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for _ in range(6):  # 6 * 201 characters is deeper than the 1024 of MAXPATHLEN
            os.mkdir("d" * 200, dir_fd=fd)
            deeper = os.open("d" * 200, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = deeper
        file_fd = os.open("held.txt", os.O_RDWR | os.O_CREAT, 0o600, dir_fd=fd)
        os.close(fd)
        fd = -1
        try:
            held(f"import sys; {WAIT}", pass_fds=(file_fd,))
        finally:
            os.close(file_fd)
        with pytest.raises(InUseUnknown):
            in_use(unit, used_paths())
    finally:
        if fd != -1:
            os.close(fd)
        shutil.rmtree(unit)


def lsof_output(tmp_path, monkeypatch, *lines: str) -> set[str]:
    """Names parsed from a fake lsof that prints `lines` after the own `p` line."""
    quoted = " ".join(f"'{line}'" for line in (f"p{os.getpid()}", *lines))
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, f"printf '%s\\n' {quoted}")))
    return _lsof.paths()[0]


def long_file(tmp_path: Path, name: str = "d" * 250) -> Path:
    """A file whose path is at least TRUNCATED_NAME_LENGTH bytes long."""
    held_file = tmp_path.joinpath("unit", *[name] * 3, "held.txt")
    held_file.parent.mkdir(parents=True)
    held_file.write_text("x")
    assert len(os.fsencode(held_file)) >= _lsof.TRUNCATED_NAME_LENGTH
    return held_file


def device_inode(path: Path) -> tuple[str, str]:
    st = path.lstat()
    return f"D{st.st_dev:#x}", f"i{st.st_ino}"


@pytest.mark.macos
def test_file_held_at_a_path_of_about_800_bytes_is_in_use_by_its_real_inode(tmp_path, held):
    held_file = long_file(tmp_path)
    assert _lsof.TRUNCATED_NAME_LENGTH <= len(os.fsencode(held_file)) < 1024  # real lsof, no cut
    held(f"{OPEN}; {WAIT}", path=held_file)
    paths = used_paths()  # real lsof prints D and i; a wrong parse raises InUseUnknown here
    assert in_use(tmp_path / "unit", paths)
    assert in_use(held_file, paths)


@pytest.mark.posix
def test_lsof_asks_for_device_and_inode(tmp_path, monkeypatch):
    log = tmp_path / "args"
    body = f'echo "$@" > {log}; echo p{os.getpid()}'
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    _lsof.paths()
    args = log.read_text().split()
    assert set("pDin") <= set(args[args.index("-F") + 1])


@pytest.mark.posix
def test_long_lsof_name_is_matched_when_device_and_inode_agree(tmp_path, monkeypatch):
    held_file = long_file(tmp_path)
    dev, ino = device_inode(held_file)
    names = lsof_output(tmp_path, monkeypatch, "f4", dev, ino, f"n{held_file}")
    assert str(held_file) in names


@pytest.mark.posix
def test_long_lsof_name_of_another_inode_makes_the_check_unknown(tmp_path, monkeypatch):
    held_file = long_file(tmp_path)
    other = tmp_path / "other"
    other.write_text("y")
    dev, ino = device_inode(other)
    with pytest.raises(InUseUnknown):
        lsof_output(tmp_path, monkeypatch, "f4", dev, ino, f"n{held_file}")


@pytest.mark.posix
@pytest.mark.parametrize("which", ["device", "inode"])
def test_long_lsof_name_with_one_wrong_number_makes_the_check_unknown(tmp_path, monkeypatch, which):
    held_file = long_file(tmp_path)
    dev, ino = device_inode(held_file)
    if which == "device":
        dev = f"D{int(dev[1:], 16) + 1:#x}"
    else:
        ino = f"i{int(ino[1:]) + 1}"
    with pytest.raises(InUseUnknown):
        lsof_output(tmp_path, monkeypatch, "f4", dev, ino, f"n{held_file}")


@pytest.mark.posix
@pytest.mark.parametrize("missing", ["device", "inode", "both"])
def test_long_lsof_name_without_device_or_inode_makes_the_check_unknown(
    tmp_path, monkeypatch, missing
):
    held_file = long_file(tmp_path)
    dev, ino = device_inode(held_file)
    fields = [f for f, gone in ((dev, "device"), (ino, "inode")) if missing not in (gone, "both")]
    with pytest.raises(InUseUnknown):
        lsof_output(tmp_path, monkeypatch, "f4", *fields, f"n{held_file}")


@pytest.mark.posix
def test_long_lsof_name_with_unreadable_device_makes_the_check_unknown(tmp_path, monkeypatch):
    held_file = long_file(tmp_path)
    _, ino = device_inode(held_file)
    with pytest.raises(InUseUnknown):
        lsof_output(tmp_path, monkeypatch, "f4", "Dnot-a-number", ino, f"n{held_file}")


@pytest.mark.posix
def test_device_and_inode_of_another_file_set_do_not_count(tmp_path, monkeypatch):
    held_file = long_file(tmp_path)
    dev, ino = device_inode(held_file)
    with pytest.raises(InUseUnknown):  # the numbers belong to the file set before
        lsof_output(tmp_path, monkeypatch, "f4", dev, ino, "n/short", "f5", f"n{held_file}")
    with pytest.raises(InUseUnknown):  # the numbers belong to the file set after
        lsof_output(tmp_path, monkeypatch, "f4", f"n{held_file}", "f5", dev, ino, "n/short")


@pytest.mark.posix
def test_each_file_set_is_checked_with_its_own_numbers(tmp_path, monkeypatch):
    first = long_file(tmp_path)
    second = long_file(tmp_path / "second", "e" * 250)
    lines = []
    for number, path in enumerate((first, second), start=4):
        dev, ino = device_inode(path)
        lines += [f"f{number}", dev, ino, f"n{path}"]
    names = lsof_output(tmp_path, monkeypatch, *lines)
    assert {str(first), str(second)} <= names


@pytest.mark.posix
def test_long_lsof_name_with_a_literal_caret_is_matched_by_inode(tmp_path, monkeypatch):
    held_file = long_file(tmp_path, "^A" + "d" * 248)
    dev, ino = device_inode(held_file)
    names = lsof_output(tmp_path, monkeypatch, "f4", dev, ino, f"n{held_file}")
    assert str(held_file) in names


@pytest.mark.posix
def test_long_lsof_name_whose_only_matching_reading_has_another_inode_is_unknown(
    tmp_path, monkeypatch
):
    held_file = long_file(tmp_path, "^A" + "d" * 248)  # the file for the kept reading exists
    other = tmp_path / "other"
    other.write_text("y")
    dev, ino = device_inode(other)
    with pytest.raises(InUseUnknown):
        lsof_output(tmp_path, monkeypatch, "f4", dev, ino, f"n{held_file}")


@pytest.mark.posix
def test_short_lsof_name_needs_no_device_or_inode(tmp_path, monkeypatch):
    assert lsof_output(tmp_path, monkeypatch, "f4", "n/short/name") == {"/short/name"}


@pytest.mark.posix
def test_missing_long_lsof_name_makes_the_check_unknown(tmp_path, monkeypatch):
    missing = "/" + "/".join(["d" * 250] * 4)
    body = f"printf '%s\\n' 'p{os.getpid()}' 'n{missing}'"
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    with pytest.raises(InUseUnknown):
        _lsof.paths()


@pytest.mark.posix
def test_missing_short_lsof_name_is_ignored(tmp_path, monkeypatch):
    body = f"printf '%s\\n' 'p{os.getpid()}' 'n/no/such/file'"
    monkeypatch.setattr(_lsof, "_LSOF", str(fake_lsof(tmp_path, body)))
    assert _lsof.paths()[0] == {"/no/such/file"}


# A psutil call that raises SystemError (macOS proc_cmdline) counts as denied -----


@pytest.mark.linux
def test_system_error_from_cmdline_skips_the_process_and_logs_it_once(
    tmp_path, monkeypatch, capsys
):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("x")
    broken = SystemError("proc_cmdline returned a result with an exception set")
    fake_processes(
        monkeypatch,
        FakeProc(pid=40, name="login", cmdline=broken),
        FakeProc(pid=41, cmdline=["tool", str(unit / "f")]),
    )
    without_proc_fds(monkeypatch)
    assert in_use(unit, used_paths())
    [line] = blind_lines(capsys)
    assert "process 40 (login)" in line


@pytest.mark.linux
@pytest.mark.parametrize("source", [*LINUX_SOURCES, "uids"])
def test_system_error_from_another_source_skips_the_process_and_logs_it_once(
    tmp_path, monkeypatch, capsys, source
):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("x")
    fake_processes(
        monkeypatch,
        FakeProc(pid=40, name="login", **{source: SystemError("boom")}),
        FakeProc(pid=41, cmdline=["tool", str(unit / "f")]),
    )
    without_proc_fds(monkeypatch)
    assert in_use(unit, used_paths())
    [line] = blind_lines(capsys)
    assert ("process 40 (login)" if source != "uids" else ": login") in line


@pytest.mark.linux
def test_system_error_from_the_name_and_command_line_is_reported_as_unreadable(monkeypatch, capsys):
    broken = SystemError("boom")
    fake_processes(monkeypatch, FakeProc(pid=40, name=broken, cmdline=broken, cwd=broken))
    without_proc_fds(monkeypatch)
    used_paths()
    [line] = blind_lines(capsys)
    assert "process 40 (command not readable)" in line


@pytest.mark.posix
@pytest.mark.parametrize("call", ["status", "create_time"])
def test_system_error_while_checking_what_lsof_omitted_logs_the_process(monkeypatch, capsys, call):
    fake_processes(monkeypatch, FakeProc(pid=40, name="login", **{call: SystemError("boom")}))
    monkeypatch.setattr(_lsof, "paths", lambda: (set(), set()))
    _macos.used_paths()
    [line] = blind_lines(capsys)
    assert "process 40 (login)" in line
