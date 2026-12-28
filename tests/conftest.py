import errno
import io
import itertools
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import zipfile
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import astuple, dataclass, field
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from housekeeping import platform, sibling_dirs, trash, units
from housekeeping.config import Config
from housekeeping.trash import purge

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes

    collect_ignore = ["test_platform_posix.py"]  # it imports the POSIX drivers
else:
    import fcntl
    import resource

    # They import what only Windows has.
    collect_ignore = ["test_chores_windows.py", "test_platform_windows.py"]

# The signals that end a run: Ctrl-C, the end of the session, and a plain kill.
ENDING_SIGNALS = (signal.SIGINT, signal.SIGBREAK if WINDOWS else signal.SIGHUP, signal.SIGTERM)
_PREFIXES = (
    "XDG_", "UV_", "BAZELISK_", "npm_config_", "NPM_CONFIG_", "HOMEBREW_", "RUSTUP_",
    "CARGO_", "DOCKER_", "PRE_COMMIT", "PREK_", "GIT_", "HOUSEKEEPING_", "NODE_", "FNM_",
)  # fmt: skip
_NAMES = ("VIRTUAL_ENV", "CONDA_PREFIX", "RUSTC_BOOTSTRAP")
# A PATH with the system's own programs only, so without the rustup proxies in ~/.cargo/bin.
SYSTEM_PATH = str(Path(os.environ["SYSTEMROOT"], "System32")) if WINDOWS else "/usr/bin:/bin"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point the home at a temp dir and drop every variable that could reach real tools."""
    for name in list(os.environ):
        if name.startswith(_PREFIXES) or name in _NAMES:
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    for name, value in home_env(home).items():
        monkeypatch.setenv(name, value)
    return home


def home_env(home):
    """The variables that lead a process to `home` and to the caches in it, not to the real ones.

    On Windows they also hold SYSTEMROOT, without which Python does not start, and PATHEXT,
    without which pre-commit and prek find no git.
    """
    if not WINDOWS:
        return {"HOME": str(home)}
    local = str(home / "AppData" / "Local")
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData" / "Roaming"),
        "LOCALAPPDATA": local,
        "WIN_PD_OVERRIDE_LOCAL_APPDATA": local,  # platformdirs asks the system for the folder
        "SYSTEMROOT": os.environ["SYSTEMROOT"],
        "PATHEXT": os.environ["PATHEXT"],
    }


@pytest.fixture
def default_signals():
    """Give each ending signal its default action, whatever this process inherited."""
    defaults = {signal.SIGINT: signal.default_int_handler}
    saved = {
        number: signal.signal(number, defaults.get(number, signal.SIG_DFL))
        for number in ENDING_SIGNALS
    }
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


def long_path(path):
    """The path in a form that the system accepts at any length. Windows stops at 260 otherwise."""
    return Path(f"\\\\?\\{path}") if WINDOWS else path


def set_times(path, *times, **ns):
    """os.utime that never follows a link. Python has no such call on Windows."""
    if not WINDOWS:
        os.utime(path, *times, **ns, follow_symlinks=False)
        return
    values = ns["ns"] if ns else [int(time * 10**9) for time in times[0]]
    ticks = [value // 100 + 116444736000000000 for value in values]  # 100 ns units since 1601
    atime, mtime = (wintypes.FILETIME(t & 0xFFFFFFFF, t >> 32) for t in ticks)
    write_attributes, the_link_itself = 0x100, 0x00200000  # OPEN_REPARSE_POINT
    with _windows_handle(path, write_attributes, flags=the_link_itself) as (kernel32, handle):
        kernel32.SetFileTime.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 3]
        if not kernel32.SetFileTime(handle, None, ctypes.byref(atime), ctypes.byref(mtime)):
            raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def unlistable(path, mode=0):
    """Make a read of `path` raise PermissionError, until the block ends.

    POSIX gives it `mode`. Windows holds a handle that shares nothing: lstat still works, a
    read, a listing, a rename and a delete do not.
    """
    if WINDOWS:
        list_directory = 0x1
        with _windows_handle(path, list_directory, share=0):
            yield
        return
    before = stat.S_IMODE(os.stat(path).st_mode)
    os.chmod(path, mode)
    try:
        yield
    finally:
        os.chmod(path, before)


@contextmanager
def unwritable(directory):
    """Let nobody create an entry in the directory, until the block ends."""
    if not WINDOWS:
        before = stat.S_IMODE(os.stat(directory).st_mode)
        os.chmod(directory, 0o500)
        try:
            yield
        finally:
            os.chmod(directory, before)
        return
    everyone = "*S-1-1-0"
    icacls = ["icacls", str(directory)]
    subprocess.run([*icacls, "/deny", f"{everyone}:(WD,AD)"], check=True, capture_output=True)
    try:
        yield
    finally:
        subprocess.run([*icacls, "/remove:d", everyone], check=True, capture_output=True)


@contextmanager
def _windows_handle(path, access, *, share=0x7, flags=0):
    """Hold a handle on a file or a directory. Yield kernel32 and the handle."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]  # fmt: skip
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    open_existing, backup_semantics = 3, 0x02000000  # the latter opens a directory
    handle = kernel32.CreateFileW(
        str(path), access, share, None, open_existing, backup_semantics | flags, None
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield kernel32, handle
    finally:
        kernel32.CloseHandle(handle)


# Windows opens and closes these in any process, at any time: connections to its services, and the
# threads of its own thread pool, each with an event.
_HANDLES_OF_WINDOWS = {"ALPC Port", "Event", "Thread"}


def handles():
    """How many handles this process has of each type, without the types that Windows itself opens
    and closes. A leaked one of those is not seen.
    """
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.ULONG, wintypes.LPVOID,
    ]  # fmt: skip
    ntdll.NtQueryObject.argtypes = ntdll.NtQueryInformationProcess.argtypes
    this_process, process_handle_information, object_type_information = -1, 51, 2
    word = ctypes.c_size_t
    table = (word * 100_000)()  # 5 words per handle, after a count and a reserved word
    assert not ntdll.NtQueryInformationProcess(
        this_process, process_handle_information, table, ctypes.sizeof(table), None
    )
    types = Counter()
    for handle in table[2 : 2 + 5 * table[0] : 5]:
        info = (word * 128)()  # starts with a UNICODE_STRING: a length in bytes, then a pointer
        if ntdll.NtQueryObject(handle, object_type_information, info, ctypes.sizeof(info), None):
            continue  # closed since the list was made, so it is not a leaked one
        types[ctypes.wstring_at(info[1], (info[0] & 0xFFFF) // 2)] += 1
    return Counter({name: n for name, n in types.items() if name not in _HANDLES_OF_WINDOWS})


@contextmanager
def hold_lock(path):
    """Hold the lock that the tools take on `path`, until the block ends."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if WINDOWS:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if WINDOWS:  # a close alone frees the lock only when the system gets to it
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def program(path, source):
    """Make an executable that runs the Python `source`. Return its path: on Windows, `path`.exe."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        path.write_text(f"#!{sys.executable}\n{source}")
        path.chmod(0o755)
        return path
    path = path.with_name(f"{path.name}.exe")
    code = io.BytesIO()
    with zipfile.ZipFile(code, "w") as archive:
        archive.writestr("__main__.py", source)
    path.write_bytes(_launcher() + f'#!"{sys.executable}"\n'.encode() + code.getvalue())
    return path


def _launcher():
    """The start of each .exe that pip makes. It runs the zip behind it with the Python it names."""
    import ensurepip

    [wheel] = Path(ensurepip.__file__).parent.glob("_bundled/pip-*.whl")
    with zipfile.ZipFile(wheel) as pip:
        return pip.read("pip/_vendor/distlib/t64.exe")


@dataclass(frozen=True)
class Answer:
    """What a fake tool prints, as UTF-8 and with no newline added, and its exit code."""

    stdout: str = ""
    stderr: str = ""
    code: int = 0


@dataclass(frozen=True)
class Call:
    """One call of a fake tool. On Windows, the names in `env` are in upper case."""

    args: tuple[str, ...]
    env: dict[str, str] = field(repr=False)  # a failed assertion must not print the environment


@dataclass(frozen=True)
class FakeTool:
    path: Path  # the executable
    _record: Path

    @property
    def calls(self) -> list[Call]:
        """The calls so far, in order."""
        if not self._record.exists():
            return []
        with self._record.open(encoding="utf-8") as lines:
            return [Call(tuple(args), env) for args, env in map(json.loads, lines)]


_FAKE_TOOL = """\
import json, os, sys
args = tuple(sys.argv[1:])
with open({record!a}, "a", encoding="utf-8") as record:
    record.write(json.dumps([args, dict(os.environ)]) + "\\n")
answer = {answers!a}.get(args, {otherwise!a})
if answer is None:
    sys.stderr.write(f"fake tool: no answer for the arguments {{args}}\\n")
    sys.exit(97)
sys.stdout.buffer.write(answer[0].encode())
sys.stderr.buffer.write(answer[1].encode())
sys.exit(answer[2])
"""


def fake_tool(path, answers, *, otherwise=None) -> FakeTool:
    """A program that answers each call by its arguments, from `answers`, and records it.

    A call that `answers` does not hold gets `otherwise`. Without that, it exits 97 and names its
    arguments.
    """
    record = path.with_name(f"{path.name}.calls")
    record.unlink(missing_ok=True)
    source = _FAKE_TOOL.format(
        record=str(record),
        answers={args: astuple(answer) for args, answer in answers.items()},
        otherwise=otherwise and astuple(otherwise),
    )
    return FakeTool(program(path, source), record)


def before(monkeypatch, owner, name, act, when=lambda *args: True):
    """Run act() once, right before the first call of owner.name whose arguments `when` accepts.

    Return a function that says whether act() ran.
    """
    real = getattr(owner, name)
    todo = [act]

    def hooked(*args, **kwargs):
        if todo and when(*args):
            todo.pop()()
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, hooked)
    return lambda: not todo


def refuse(monkeypatch, member: Path, error: OSError, before=lambda: None) -> None:
    """The move of `member` fails with `error`, right after `before` ran."""
    real = platform.move

    def move(src, dst):
        if src == member:
            before()
            raise error
        return real(src, dst)

    monkeypatch.setattr(platform, "move", move)


def on_data_volume(path) -> Path:
    """The path as macOS also accepts it: below the mount point of the volume that holds it."""
    return Path(f"/System/Volumes/Data{os.path.realpath(path)}")


def answer_lookups(monkeypatch, name, *, exists):
    """State whether a lookup of any path with the last name `name` finds an entry."""
    real = platform.lstat

    def lstat(path, **kwargs):
        parent, last = os.path.split(path)
        if last != name:
            return real(path, **kwargs)
        if not exists:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        return real(parent)

    monkeypatch.setattr(platform, "lstat", lstat)


def dir_type(directory):
    """The platform's class of open directories, for a test that hooks one of its methods."""
    with platform.open_dir(directory, grantable=False) as probe:
        return type(probe)


# The drive letters that tests define, and those that tests need to be missing. No letter is in both,
# so no test defines one that another worker, or another run of the suite, needs to be missing.
_TO_DEFINE, _TO_MISS = "VUTSRQPONM", "ZYXW"


def _stands_for_nothing(letter):
    no_root = 1
    return ctypes.WinDLL("kernel32").GetDriveTypeW(f"{letter}\\") == no_root


@pytest.fixture
def free_letter():
    """A drive letter for the test to define. No other test gets it before this one has ended, also
    not in another worker or in another run of the suite: a mutex with its name says that it is taken.
    """
    kernel32, already_exists = ctypes.WinDLL("kernel32", use_last_error=True), 183
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    for name in _TO_DEFINE:
        ctypes.set_last_error(0)
        mutex = kernel32.CreateMutexW(None, False, f"housekeeping-tests-drive-{name}")
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        taken = ctypes.get_last_error() == already_exists
        try:
            if not taken and _stands_for_nothing(f"{name}:"):
                yield f"{name}:"
                return
        finally:
            kernel32.CloseHandle(mutex)
    pytest.fail(f"Each of the drive letters {_TO_DEFINE} is in use.")


SHARE = "\\\\localhost\\C$"  # the C: drive of this machine. Only an administrator can open it.


def names_that_say_little(path):
    """Other names for `path`, on C:, that may lead to it, though nothing here tells so."""
    assert path.drive == "C:"
    rest = str(path)[2:]
    missing = next(f"{name}:" for name in _TO_MISS if _stands_for_nothing(f"{name}:"))
    return {
        "missing letter": f"{missing}{rest}",
        "share": f"{SHARE}{rest}",
        "missing share": f"\\\\localhost\\claude-housekeeping-no-such-share{rest}",
    }


@contextmanager
def child(code, *args, **options):
    """Run Python code in a child that prints a line when it is ready. It ends with the block."""
    process = subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **options,
    )  # fmt: skip
    try:
        assert process.stdout.readline() == "ready\n"
        yield process
    finally:
        process.stdin.close()
        process.wait()
        process.stdout.close()


_LOAD = """
import ctypes, os, sys
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.LoadLibraryW.restype = ctypes.c_void_p
if not kernel32.LoadLibraryW(os.environ["HK_DLL"]):
    raise ctypes.WinError(ctypes.get_last_error())
print("ready", flush=True)
sys.stdin.read()
"""


def loading(dll):
    """A process that has the DLL loaded. Neither its arguments nor its directory name it."""
    return child(_LOAD, env={**os.environ, "HK_DLL": str(dll)})


def dll_in(directory):
    """A DLL in the directory, which is made if it is missing."""
    os.makedirs(directory, exist_ok=True)
    source = Path(os.environ["SYSTEMROOT"], "System32", "version.dll")
    return Path(shutil.copyfile(source, directory / "n.dll"))


def deny_unlink(monkeypatch, directory, denied):
    """Refuse to unlink every entry with the name `denied`. `directory` is any that exists."""
    kind = dir_type(directory)
    real = kind.unlink

    def deny(self, name):
        if name == denied:
            raise PermissionError(errno.EACCES, "denied", str(self.path / name))
        return real(self, name)

    monkeypatch.setattr(kind, "unlink", deny)


def spy_on_sync(monkeypatch, note):
    """Call note(inode) after each sync that reaches the drive itself.

    Where fcntl has F_FULLFSYNC (macOS), fsync leaves the data in the drive's cache and does not count.
    """
    full = None if WINDOWS else getattr(fcntl, "F_FULLFSYNC", None)
    owner, name = (os, "fsync") if full is None else (fcntl, "fcntl")
    real = getattr(owner, name)

    def spy(fd, *args):
        result = real(fd, *args)
        if full is None or args[:1] == (full,):
            note(os.fstat(fd).st_ino)
        return result

    monkeypatch.setattr(owner, name, spy)


# Chores that wait, on Windows =====

# The parent of the process does not matter: it ends at the latest when the test does.
HOLD = """
import os, signal, socket
signal.signal(signal.SIGBREAK, signal.SIG_IGN)  # so that only the runner can end it
line = socket.create_connection(("127.0.0.1", int(os.environ["HOLD_PORT"])))
line.sendall(b"%d\\n" % os.getpid())
print("held", flush=True)
line.recv(1)
"""
HOLD_WITH_A_CHILD = f"""
import subprocess, sys
child = subprocess.Popen([sys.executable, "-c", {HOLD!r}], stdout=subprocess.PIPE)
child.stdout.readline()
{HOLD}"""


# Run before HOLD: the access list of the process now denies every right to everybody.
DENY = """
import ctypes
descriptor = ctypes.c_void_p()
advapi32, kernel32 = ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32")
kernel32.GetCurrentProcess.restype = ctypes.c_void_p
advapi32.SetKernelObjectSecurity.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]
assert advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
    "D:(D;;0x1fffff;;;WD)", 1, ctypes.byref(descriptor), None
)
dacl = 4
assert advapi32.SetKernelObjectSecurity(kernel32.GetCurrentProcess(), dacl, descriptor)
"""
HOLD_WITH_A_CHILD_THAT_DENIES = HOLD_WITH_A_CHILD.replace(repr(HOLD), repr(DENY + HOLD))


@contextmanager
def without_debug_privilege():
    """This process may open only what the access lists allow, as one that is not elevated."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
        wintypes.LPVOID,
    ]  # fmt: skip
    query, adjust, enabled = 0x8, 0x20, 0x2
    luid, token = wintypes.LARGE_INTEGER(), wintypes.HANDLE()
    this_process = wintypes.HANDLE(_winapi.GetCurrentProcess())
    assert advapi32.OpenProcessToken(this_process, query | adjust, ctypes.byref(token))
    assert advapi32.LookupPrivilegeValueW(None, "SeDebugPrivilege", ctypes.byref(luid))

    def adjust_to(attributes):
        state = struct.pack("<LqL", 1, luid.value, attributes)
        assert advapi32.AdjustTokenPrivileges(token, False, state, 0, None, None)

    try:
        adjust_to(0)
        yield
    finally:
        adjust_to(enabled)
        _winapi.CloseHandle(token.value)


class WaitingProcess:
    """A process that runs HOLD."""

    def __init__(self, line):
        self._line = line
        with line.makefile("rb") as text:
            self.pid = int(text.readline())
        synchronize, terminate = 0x100000, 0x1
        self._handle = _winapi.OpenProcess(synchronize | terminate, False, self.pid)

    def has_ended(self, *, within=0):
        """`within` is in seconds: the failure bound where nothing says that it has ended."""
        return _winapi.WaitForSingleObject(self._handle, within * 1000) == _winapi.WAIT_OBJECT_0

    def release(self):
        self._line.close()

    def close(self):
        self._line.close()
        _winapi.CloseHandle(self._handle)


@pytest.fixture
def waiting(monkeypatch):
    """waiting() waits for the next process that runs HOLD."""
    with ExitStack() as stack:
        server = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        server.settimeout(60)  # failure bound: a chore that never starts
        monkeypatch.setenv("HOLD_PORT", str(server.getsockname()[1]))
        yield lambda: stack.enter_context(closing(WaitingProcess(server.accept()[0])))


# Siblings that cannot be deleted =====

_STUCK_DEPTH = 100


def stuck_sibling(parent, *targets):
    """A sibling in the recorded directory `parent`, too deep for the purge of `purge_in_vain`.

    At its bottom it holds a symlink to each target.
    """
    sibling_dirs.remember(Path(os.path.realpath(parent)))
    bottom = parent.joinpath(".housekeeping-trash-0123456789abcdef", *["d"] * _STUCK_DEPTH)
    bottom = long_path(bottom)
    bottom.mkdir(parents=True)
    for index, target in enumerate(targets):
        (bottom / f"link{index}").symlink_to(target)


def siblings_in(parent):
    return sorted(parent.glob(".housekeeping-trash-*"))


def purge_in_vain():
    """A purge that claims every sibling and can delete none. Return its messages.

    The delete holds one open file for each level, so a low limit makes the system refuse it.
    Windows has no such limit, so there the delete itself is replaced.
    """
    config = Config(trash_dirs=(), log_path=None, log_count=5, log_age=None, log_size=None)
    if WINDOWS:

        def refuse(*args, **kwargs):
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(trash, "_delete", refuse)
            return purge(config)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    # The test can inherit files with high numbers, so what counts is the free numbers below the limit.
    taken = {int(fd) for fd in os.listdir("/dev/fd")}
    free = (number for number in itertools.count() if number not in taken)
    limit = next(itertools.islice(free, _STUCK_DEPTH // 5, None))
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        return purge(config)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


# Chore test helpers =====

CHORES = Path(__file__).resolve().parent.parent / "chores"


def simulate_now(t):
    return {"HOUSEKEEPING_NOW": str(t)}


def stamp(path, at):
    """Set the atime and mtime of path to the absolute time at, without following a symlink."""
    set_times(path, (at, at))


def run_chore(name, home, config=None, env=None, cwd=None):
    """Run chores/<name>.py with a fake HOME, an optional config.yaml and only the given variables."""
    home = Path(home)
    if config is not None:
        target = home / ".config" / "housekeeping" / "config.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w") as out:
            YAML().dump(config, out)
    child_env = {**home_env(home), "PATH": os.environ["PATH"], **(env or {})}
    return subprocess.run(
        [sys.executable, str(CHORES / f"{name}.py")],
        env=child_env,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=600,  # failure bound: a hung chore fails the test
    )
