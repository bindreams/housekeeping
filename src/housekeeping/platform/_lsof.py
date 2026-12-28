"""Run lsof for this user and parse its names (macOS)."""

import os
import re
import subprocess
from dataclasses import dataclass, field

from housekeeping.platform._common import InUseUnknown

_LSOF = "/usr/sbin/lsof"
_LSOF_FIELDS = "pfDin"
_ESCAPES = {b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"\\": b"\\"}
_BACKSLASH = re.compile(rb"\\(x[0-9a-fA-F]{2}|[bfnrt\\])")
_CARET = re.compile(rb"\^([@-_?])")
_CARET_AT = re.compile(rb"(?=\^[@-_?])")
TRUNCATED_NAME_LENGTH = 768  # MAXPATHLEN (1024) minus 256, a maximum component and its slash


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


def paths() -> tuple[set[str], set[int]]:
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
