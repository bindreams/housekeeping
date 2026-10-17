"""Find the paths that a running process of this user uses."""

import ctypes
import errno
import functools
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from housekeeping import log

_LSOF = "/usr/sbin/lsof"
_SKIP = (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied)
# psutil raises SystemError on macOS for a process whose command line it cannot read.
_DENIED_BY_PSUTIL = (psutil.AccessDenied, SystemError)
_NOT_OPEN = (errno.ENOENT, errno.ESRCH)  # the fd or the process is gone
_DENIED = (errno.EACCES, errno.EPERM)  # skipped like psutil.AccessDenied
_LSOF_FIELDS = "pfDin"
_PATH_BUFFER = 4096
_ESCAPES = {b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"\\": b"\\"}
_BACKSLASH = re.compile(rb"\\(x[0-9a-fA-F]{2}|[bfnrt\\])")
_CARET = re.compile(rb"\^([@-_?])")
_CARET_AT = re.compile(rb"(?=\^[@-_?])")
TRUNCATED_NAME_LENGTH = 768  # MAXPATHLEN (1024) minus 256, a maximum component and its slash


class InUseUnknown(Exception):
    """The list of used paths is not known, so the chore must delete nothing."""


def _backslash_bytes(code: bytes) -> bytes:
    return bytes([int(code[1:], 16)]) if code[:1] == b"x" else _ESCAPES[code]


def _caret_byte(char: bytes) -> bytes:
    return b"\x7f" if char == b"?" else bytes([char[0] - 64])


def _steps(raw: bytes, i: int) -> list[tuple[bytes, int]]:
    """The ways to read `raw` at `i`: pairs of the bytes that they make and the raw length used."""
    if match := _BACKSLASH.match(raw, i):
        return [(_backslash_bytes(match[1]), match.end() - i)]
    if match := _CARET.match(raw, i):
        # A kept caret goes on at X, which may start an escape.
        return [(_caret_byte(match[1]), 2), (b"^", 1)]
    return [(raw[i : i + 1], 1)]


def _one_reading(raw: bytes, decode_carets: bool) -> bytes:
    """Read `raw` with each `^X` decoded, or each kept."""
    out, i = b"", 0
    while i < len(raw):
        piece, step = _steps(raw, i)[0 if decode_carets else -1]
        out, i = out + piece, i + step
    return out


def _reads_as(raw: bytes, name: bytes) -> bool:
    """True when some reading of `raw` makes `name`. The search is by position, not by reading."""
    reach: list[set[int]] = [set() for _ in range(len(raw) + 1)]
    reach[0].add(0)
    for i in range(len(raw)):
        for j in reach[i]:
            for piece, step in _steps(raw, i):
                if name.startswith(piece, j):
                    reach[i + step].add(j + len(piece))
    return len(name) in reach[len(raw)]


def _entries(directory: bytes) -> list[bytes] | None:
    """The names in the directory. None when it is missing or not a directory."""
    try:
        return os.listdir(directory or b"/")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        shown = directory.decode("utf-8", errors="replace")
        raise InUseUnknown(f"Cannot list {shown} to read a name from lsof: {error}") from error


def _lsof_names(raw: bytes) -> set[str]:
    """Candidate names for one lsof name field.

    lsof escapes `\\`, so a backslash escape always decodes. It does not escape `^`, so
    each `^X` may be a control byte or a literal. The readings of a component that has such
    a `^X` are the names in the directory that it can make. A surplus candidate only keeps
    a unit, and a name that does not exist is kept as read with every `^X` kept and with
    every `^X` decoded, after the directories above it that do exist.
    """
    parts = raw.split(b"/")  # a name starts with "/", and "^X" is never "/"
    prefixes, dead = [b""], []  # the readings so far; the (reading, parts left) that do not exist
    for index, part in enumerate(parts[1:], start=1):
        if not _CARET_AT.search(part):
            prefixes = [prefix + b"/" + _one_reading(part, False) for prefix in prefixes]
            continue
        found = []
        for prefix in prefixes:
            entries = _entries(prefix)
            matches = [e for e in entries or () if _reads_as(part, e)]
            found += [prefix + b"/" + e for e in matches]
            if not matches:
                dead.append((prefix, index))
        prefixes = found
    names = list(prefixes)
    for prefix, index in dead:
        rest = b"/" + b"/".join(parts[index:])
        names += [prefix + _one_reading(rest, decode) for decode in (False, True)]
    return {name.decode("utf-8", errors="surrogateescape") for name in names}


def _is_cut_candidate(candidates: set[str]) -> bool:
    """The kernel cuts a path deeper than MAXPATHLEN at a component boundary, from the front."""
    longest = max(len(c.encode("utf-8", errors="surrogateescape")) for c in candidates)
    return longest >= TRUNCATED_NAME_LENGTH


def _is_file(path: str, device: int, inode: int) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) == (device, inode)


def _number(text: bytes | None, base: int) -> int | None:
    try:
        return None if text is None else int(text, base)
    except ValueError:
        return None


@dataclass
class _FileSet:
    """The fields of one open file in `lsof -F` output. A file set starts at `f`."""

    raw_names: list[bytes] = field(default_factory=list)
    device: bytes | None = None
    inode: bytes | None = None

    def paths(self) -> set[str]:
        found: set[str] = set()
        for raw in self.raw_names:
            candidates = _lsof_names(raw)
            if _is_cut_candidate(candidates):
                candidates = self._same_file(candidates)
            found |= candidates
        return found

    def _same_file(self, candidates: set[str]) -> set[str]:
        """The candidates that are the open file. A cut tail can equal another real path."""
        device, inode = _number(self.device, 16), _number(self.inode, 10)
        same: set[str] = set()
        if device is not None and inode is not None:
            same = {c for c in candidates if _is_file(c, device, inode)}
        if not same:
            raise InUseUnknown("lsof printed a name that is cut or is not the open file.")
        return same


def _lsof_paths() -> tuple[set[str], set[int]]:
    """Absolute names from lsof, in the on-disk case and normalization, and the PIDs it lists."""
    env = {**os.environ, "LC_ALL": "en_US.UTF-8"}
    cmd = [_LSOF, "-b", "-w", "-n", "-P", "-F", _LSOF_FIELDS, "-u", str(os.getuid())]
    try:
        done = subprocess.run(
            cmd, capture_output=True, env=env, check=False, stdin=subprocess.DEVNULL
        )
    except OSError as error:
        raise InUseUnknown(f"Cannot run lsof: {error}") from error
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", errors="replace").strip()
        raise InUseUnknown(f"lsof exited with {done.returncode}: {stderr}")
    out = done.stdout
    names: set[str] = set()
    pids: set[int] = set()
    current = _FileSet()
    for line in out.split(b"\n"):
        if line[:1] in (b"p", b"f"):
            names |= current.paths()
            current = _FileSet()
            if line[:1] == b"p" and (pid := _number(line[1:], 10)) is not None:
                pids.add(pid)
        elif line.startswith(b"D"):
            current.device = line[1:]
        elif line.startswith(b"i"):
            current.inode = line[1:]
        elif line.startswith(b"n/"):
            current.raw_names.append(line[1:])
    names |= current.paths()
    if os.getpid() not in pids:
        raise InUseUnknown("lsof did not list this process.")
    return names, pids


def _libc_realpath(path: str) -> str | None:
    """macOS realpath(3). It returns the on-disk case and normalization and opens nothing."""
    buffer = ctypes.create_string_buffer(_PATH_BUFFER)
    if _libc().realpath(os.fsencode(path), buffer) is None:
        return None
    return os.fsdecode(buffer.value)


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_ushort),
        ("reserved", ctypes.c_ushort),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMN_NAME = 0x1
_FSOPT_NOFOLLOW = 0x1


@functools.cache
def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.realpath.restype = ctypes.c_void_p
    libc.realpath.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    libc.getattrlist.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(_AttrList),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    ]
    return libc


def _on_disk_name(path: str) -> str | None:
    """The on-disk name of the entry from getattrlist. A symlink is not followed.

    It needs search permission on the parents and opens nothing.
    """
    wanted = _AttrList(_ATTR_BIT_MAP_COUNT, 0, _ATTR_CMN_NAME, 0, 0, 0, 0)
    buffer = ctypes.create_string_buffer(_PATH_BUFFER)
    args = (os.fsencode(path), ctypes.byref(wanted), buffer, len(buffer), _FSOPT_NOFOLLOW)
    if _libc().getattrlist(*args):
        return None
    # The buffer holds a length, then an attrreference whose offset counts from itself.
    offset = ctypes.c_int32.from_buffer(buffer, 4).value
    length = ctypes.c_uint32.from_buffer(buffer, 8).value
    return os.fsdecode(ctypes.string_at(ctypes.addressof(buffer) + 4 + offset, length - 1))


def _realpath(path: str) -> str:
    if sys.platform == "darwin":
        return _libc_realpath(path) or os.path.realpath(path)
    return os.path.realpath(path)


def canonical(path: str) -> str:
    """The real path in the form that lsof prints. A symlink keeps its own name.

    On macOS lsof prints the on-disk case and Unicode normalization. A path that is
    spelled in another way must get the same form, or a used unit looks unused. A
    symlink's own name gets that form from getattrlist, because realpath resolves it.
    """
    if os.path.islink(path):
        parent, name = os.path.split(path)
        if sys.platform == "darwin":
            name = _on_disk_name(path) or name
        return os.path.join(_realpath(parent or "."), name)
    return _realpath(path)


def _call(proc: psutil.Process, method: str, denied: list[str] | None = None):
    """Call a psutil method. A gone process gives None. A denied one also gives None and is noted."""
    try:
        return getattr(proc, method)()
    except _DENIED_BY_PSUTIL:
        if denied is not None:
            denied.append(method)
        return None
    except _SKIP:
        return None
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:  # psutil lets this through for cwd and exe
            raise InUseUnknown(
                f"The {method} of process {proc.pid} is too long to read."
            ) from error
        raise


def _raise_if_doubt(error: OSError, path: str, denied: list[str]) -> None:
    """Return when `error` means the fd or process is gone or denied; else the check is unknown.

    A denial goes to `denied`. A gone fd or process is not open, so it is not noted.
    """
    if error.errno in _DENIED:
        denied.append(path)
    elif error.errno not in _NOT_OPEN:
        raise InUseUnknown(f"Cannot read {path}: {error}") from error


def _proc_fd_paths(pid: int, proc_root: str = "/proc", denied: list[str] | None = None) -> set[str]:
    """Targets of the fd links, for every fd.

    psutil `open_files` leaves out directories and, without a message, an fd whose path
    is longer than PATH_MAX (readlink gives ENAMETOOLONG). Such an fd makes the check unknown.
    A link or directory that the kernel denies is skipped and appended to `denied`.
    """
    denied = [] if denied is None else denied
    fd_dir = os.path.join(proc_root, str(pid), "fd")
    found: set[str] = set()
    try:
        names = os.listdir(fd_dir)
    except OSError as error:
        _raise_if_doubt(error, fd_dir, denied)
        return found
    for name in names:
        link = os.path.join(fd_dir, name)
        try:
            target = os.readlink(link)
        except OSError as error:
            _raise_if_doubt(error, link, denied)
            continue
        if os.path.isabs(target):
            found.add(target)
            found.add(target.removesuffix(" (deleted)"))
    return found


def _psutil_paths(proc: psutil.Process, linux: bool, denied: list[str]) -> set[str]:
    """Paths of one process. `denied` collects each source that the process denies (Linux)."""
    found: set[str] = set()
    if linux:
        found.update(f.path for f in _call(proc, "open_files", denied) or ())
        found.update(m.path for m in _call(proc, "memory_maps", denied) or ())
        found.add(_call(proc, "cwd", denied) or "")
        found.add(_call(proc, "exe", denied) or "")
        found |= _proc_fd_paths(proc.pid, denied=denied)
    found = {p for p in found if os.path.isabs(p)}
    for arg in _call(proc, "cmdline", denied) or ():
        if os.path.isabs(arg) and os.path.lexists(arg):
            found.add(canonical(arg))
    return found


def _command(proc: psutil.Process) -> str:
    """The process name, or the program of its command line. Arguments can hold secrets."""
    try:
        if name := proc.name():
            return name
    except (psutil.Error, SystemError):
        pass
    try:
        if program := proc.cmdline()[:1]:
            return program[0]
    except (psutil.Error, SystemError):
        pass
    return "command not readable"


def _log_blind(proc: psutil.Process, cause: str) -> None:
    log.info(
        f"The in-use check cannot see the open files of process {proc.pid} "
        f"({_command(proc)}). {cause}"
    )


def _lsof_omitted(proc: psutil.Process, since: float) -> bool:
    """True for a live process that lsof did not list, though it existed when lsof started.

    A zombie holds no files. A process that started after `since` can be missing from the list.
    """
    try:
        if proc.status() == psutil.STATUS_ZOMBIE:
            return False
        return proc.create_time() < since
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except _DENIED_BY_PSUTIL:
        return True


def _acts_as(proc: psutil.Process, uid: int, denied: list[str]) -> bool:
    """True when the real, effective or saved uid of the process is `uid`.

    A process with any of them can open this user's files. A denied read of the uids
    counts as yes and goes to `denied`. A gone process is not open, so it counts as no.
    """
    try:
        ids = proc.uids()
    except _DENIED_BY_PSUTIL:
        denied.append("uids")
        return True
    except _SKIP:
        return False
    return uid in (ids.real, ids.effective, ids.saved)


def used_paths() -> frozenset[str]:
    """Used paths and every directory above them.

    A process that hides its open files is skipped, and the check logs one line for it. On
    Linux the process denies access to `/proc/<pid>`, or to its uids. On macOS lsof does not
    list it, as it does for a process that runs setuid root. lsof lists a process by its
    effective uid, so a process with another effective uid is a candidate for that line.
    """
    linux = sys.platform != "darwin"
    started = time.time()
    found, listed = (set(), None) if linux else _lsof_paths()
    uid = os.getuid()
    for proc in psutil.process_iter():
        denied: list[str] = []
        if not _acts_as(proc, uid, denied):
            continue
        found |= _psutil_paths(proc, linux, denied)
        seen = listed is not None and proc.pid in listed
        if denied and not seen:
            _log_blind(proc, "The process denies access.")
        elif listed is not None and not seen and _lsof_omitted(proc, started):
            _log_blind(proc, "lsof does not list the process.")
    paths = set(found)
    for path in found:
        paths.update(str(parent) for parent in Path(path).parents)
    return frozenset(paths)


def in_use(unit: Path, paths: frozenset[str]) -> bool:
    return canonical(str(unit)) in paths
