"""macOS."""

import ctypes
import errno
import functools
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from housekeeping import log
from housekeeping.platform._common import (
    DENIED_BY_PSUTIL,
    InUseUnknown,
    argument_paths,
    log_blind,
)
from housekeeping.platform._posix import (
    READ_FLAGS,
    TERMINATION_SIGNALS,
    ChoreProcess,
    FdDir,
    canonical_with,
    processes_of_user,
    raise_file_limit,
    try_lock,
)

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "atime_tracked",
    "canonical",
    "open_dir",
    "raise_file_limit",
    "read_quietly",
    "rearm_atime",
    "try_lock",
    "used_paths",
]

_AT_FDCWD = -2
_UTIME_OMIT = -2
_AT_SYMLINK_NOFOLLOW = 0x20
MNT_NOATIME = 0x10000000
_NS = 1_000_000_000
_UNRESETTABLE = (errno.EPERM, errno.EACCES, errno.EROFS)
_LSOF = "/usr/sbin/lsof"
_LSOF_FIELDS = "pfDin"
_PATH_BUFFER = 4096
_ESCAPES = {b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"\\": b"\\"}
_BACKSLASH = re.compile(rb"\\(x[0-9a-fA-F]{2}|[bfnrt\\])")
_CARET = re.compile(rb"\^([@-_?])")
_CARET_AT = re.compile(rb"(?=\^[@-_?])")
TRUNCATED_NAME_LENGTH = 768  # MAXPATHLEN (1024) minus 256, a maximum component and its slash


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _Statfs(ctypes.Structure):
    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


_libc = ctypes.CDLL(None, use_errno=True)
_utimensat = _libc.utimensat
_utimensat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(_Timespec), ctypes.c_int]
_futimens = _libc.futimens
_futimens.argtypes = [ctypes.c_int, ctypes.POINTER(_Timespec)]
_statfs = getattr(_libc, "statfs$INODE64", None) or _libc.statfs  # Intel macs: 64-bit inodes
_statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Statfs)]


class MacDir(FdDir):
    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        return _rearm(info, lambda atime_ns: set_atime(name, atime_ns, dir_fd=self.fd))


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    """Dir.rearm_atime for a file reached by its path. A link is not followed."""
    return _rearm(info, lambda atime_ns: set_atime(path, atime_ns))


def _rearm(info: os.stat_result, set_to: Callable[[int], None]) -> bool:
    """Lower the atime one second below the mtime, so that APFS records the next read."""
    if info.st_atime_ns < info.st_mtime_ns:
        return True
    if info.st_mtime_ns <= 0:
        return False  # APFS never updates a negative or zero atime on a read
    try:
        set_to(max(0, info.st_mtime_ns - _NS))
    except OSError as exc:
        if exc.errno not in _UNRESETTABLE:
            raise
        return False
    return True


def open_dir(path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> MacDir | None:
    return MacDir.at(path, grantable=grantable, seen=seen)


def atime_tracked(path: Path) -> bool:
    return not _statfs_flags(path) & MNT_NOATIME


def set_atime(path: Path | str, atime_ns: int, dir_fd: int | None = None) -> None:
    """Set the atime of a file. Leave its mtime and ctime."""
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    where = _AT_FDCWD if dir_fd is None else dir_fd
    if _utimensat(where, os.fsencode(path), times, _AT_SYMLINK_NOFOLLOW) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))


def set_atime_fd(fd: int, atime_ns: int) -> None:
    """Set the atime of an open file. Leave its mtime and ctime."""
    seconds, nanos = divmod(atime_ns, _NS)
    times = (_Timespec * 2)(_Timespec(seconds, nanos), _Timespec(0, _UTIME_OMIT))
    if _futimens(fd, times) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _statfs_flags(path: Path) -> int:
    buffer = _Statfs()
    if _statfs(os.fsencode(path), ctypes.byref(buffer)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(path))
    return buffer.f_flags


@contextmanager
def read_quietly(path: Path) -> Iterator[int]:
    """An fd for reading. On exit, the atime that reads moved is set back through the fd.

    A failure to set it back is logged as a warning.
    """
    fd = os.open(path, READ_FLAGS)
    try:
        before = os.fstat(fd)
        try:
            yield fd
        finally:
            _restore_atime(path, fd, before)
    finally:
        os.close(fd)


def _restore_atime(path: Path, fd: int, before: os.stat_result) -> None:
    """Set the atime back through the open fd, so a swapped path cannot redirect it."""
    try:
        if os.fstat(fd).st_atime_ns != before.st_atime_ns:
            set_atime_fd(fd, before.st_atime_ns)
    except OSError as error:
        log.warning(f"the atime of {path} cannot be restored: {error}")


# The in-use snapshot -----


def used_paths() -> frozenset[str]:
    """Paths that lsof lists for this user, and the paths that processes name as arguments.

    A process that hides its open files is skipped, and the check logs one line for it: lsof
    does not list it, as it does for a process that runs setuid root. lsof lists a process by
    its effective uid, so a process with another effective uid is a candidate for that line.
    """
    started = time.time()
    found, listed = _lsof_paths()
    for proc, denied in processes_of_user():
        found |= argument_paths(proc, denied, canonical)
        seen = proc.pid in listed
        if denied and not seen:
            log_blind(proc, "The process denies access.")
        elif not seen and _lsof_omitted(proc, started):
            log_blind(proc, "lsof does not list the process.")
    return frozenset(found)


def canonical(path: str) -> str:
    """The real path in the form that lsof prints. A symlink keeps its own name.

    lsof prints the on-disk case and Unicode normalization. A path that is spelled in
    another way must get the same form, or a used unit looks unused. A symlink's own name
    gets that form from getattrlist, because realpath resolves it.
    """
    return canonical_with(
        path, _realpath, lambda link: _on_disk_name(link) or os.path.basename(link)
    )


def _realpath(path: str) -> str:
    return _libc_realpath(path) or os.path.realpath(path)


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
    except DENIED_BY_PSUTIL:
        return True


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
    if _path_libc().realpath(os.fsencode(path), buffer) is None:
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
def _path_libc() -> ctypes.CDLL:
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
    if _path_libc().getattrlist(*args):
        return None
    # The buffer holds a length, then an attrreference whose offset counts from itself.
    offset = ctypes.c_int32.from_buffer(buffer, 4).value
    length = ctypes.c_uint32.from_buffer(buffer, 8).value
    return os.fsdecode(ctypes.string_at(ctypes.addressof(buffer) + 4 + offset, length - 1))
