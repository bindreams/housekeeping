"""Windows: directories by handle, LockFileEx, jobs, and Windows' own answer to what is in use."""

import errno
import functools
import itertools
import logging
import msvcrt
import os
import re
import secrets
import select
import signal
import socket
import stat
import subprocess
import winreg
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, suppress
from pathlib import Path
from typing import Self

import psutil

from housekeeping.names import is_own
from housekeeping.platform import _win32
from housekeeping.platform._common import (
    DENIED_BY_PSUTIL,
    DENIES_ACCESS,
    SKIP,
    BlindSpots,
    Denials,
    InUse,
    InUseUnknown,
    Note,
    call,
    command,
    ends_within,
    woken_through,
)

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "atime_tracked",
    "canonical",
    "command_line",
    "escape_literals",
    "has_long_component",
    "holds_loaded_file",
    "is_link",
    "leads_away",
    "lstat",
    "mount_points",
    "move",
    "move_back",
    "open_dir",
    "raise_file_limit",
    "read_quietly",
    "readlink",
    "realpath",
    "rearm_atime",
    "scandir",
    "sync_file",
    "try_lock",
    "used_paths",
    "woken_by_signals",
    "writable",
]

TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGBREAK)
_ACCESS_DENIED = 5
# Both rights take part in the share check, so another process cannot open the directory to
# rename or delete it. READ_ATTRIBUTES alone would not.
_TO_ENTER = _win32.TRAVERSE | _win32.READ_ATTRIBUTES
_TO_LIST = _win32.LIST_DIRECTORY | _win32.READ_ATTRIBUTES
_FILE_SYSTEM_KEY = r"SYSTEM\CurrentControlSet\Control\FileSystem"
_LAST_ACCESS_SETTING = {
    "NTFS": "NtfsDisableLastAccessUpdate",
    "ReFS": "RefsDisableLastAccessUpdate",
}


# Paths -----

_PREFIX = "\\\\?\\"
_DEVICE_PREFIX = "\\\\.\\"
_UNC_PREFIX = f"{_PREFIX}UNC\\"
_ON_A_DRIVE = re.compile(r"\\\\\?\\[A-Za-z]:\\")


def _extended(path: str | os.PathLike) -> str:
    """The absolute path in the form that Windows takes as it is, at any length.

    Otherwise Win32 drops a dot or a space at the end of a name, so that the path leads to another
    file, and stops at 260 characters. Such a form gets no `.`, `..` or `/` resolved by Windows.
    """
    path = os.fspath(path)
    if path.startswith((_PREFIX, _DEVICE_PREFIX)):
        return os.path.normpath(path)
    drive, root, _ = os.path.splitroot(path)
    if not (drive and root):
        path = os.path.join(os.path.abspath(drive) if drive else os.getcwd(), path)
    path = os.path.normpath(path)
    return _UNC_PREFIX + path[2:] if path.startswith("\\\\") else _PREFIX + path


def _plain(path: str) -> str:
    """The path without the prefix of `_extended`, as the tools and psutil spell it."""
    if path[: len(_UNC_PREFIX)].upper() == _UNC_PREFIX:
        return "\\\\" + path[len(_UNC_PREFIX) :]
    return path.removeprefix(_PREFIX) if _ON_A_DRIVE.match(path) else path


def command_line(program: Path, args: Iterable[str]) -> str:
    """With the program in quotes, which subprocess puts only around one with a space."""
    return f'"{program}" {subprocess.list2cmdline(args)}'


def escape_literals(value: str) -> str:
    """A backslash separates components, so it cannot escape a `$`. Only `${` starts a variable."""
    return re.sub(r"\\|\$(?!\{)", r"\\\g<0>", value)


@contextmanager
def _errors_of(path: str | os.PathLike) -> Iterator[None]:
    """Name the path as the caller gave it, and give the errors that `_win32.error` gives.

    For calls of Python's os. Those of _win32 do both.
    """
    try:
        yield
    except OSError as error:
        if error.winerror in (_win32.INVALID_NAME, _win32.PATH_TOO_LONG, _win32.LINK_LOOP):
            raise _win32.error(error.winerror, path) from error
        error.filename = os.fspath(path)
        raise


def _for_python(path: str | os.PathLike) -> str:
    """The path for a call of Python's os, which gives a ValueError for one that is too long."""
    extended = _extended(path)
    _win32.encode_path(extended, path)
    return extended


def realpath(path: str | os.PathLike, *, strict: bool = False) -> str:
    with _errors_of(path):
        return _plain(os.path.realpath(_for_python(path), strict=strict))


def canonical(path: str) -> str:
    """The real path in the case on disk, without a `\\\\?\\` prefix. A link keeps its own name.

    What is missing, or lies behind a loop of links, stays as it is spelled. Raises another OSError.
    """
    extended = _extended(path)
    try:
        with _win32.opened(
            extended, _win32.READ_ATTRIBUTES, _win32.SHARE_ALL, path
        ) as handle:  # only a link at the last name stays: Windows follows those above it
            return _plain(_win32.final_path(handle, path))
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
    parent, name = os.path.split(extended)
    return _plain(os.path.join(os.path.realpath(parent), name))


def has_long_component(path: str) -> bool:
    """Never: Windows calls such a name invalid, so lstat says FileNotFoundError."""
    return False


def mount_points() -> list[Path]:
    """None. A volume mounted to a folder is a link, and the root of a drive is in no directory."""
    return []


# Links -----


def lstat(path: str | os.PathLike, *, dir_fd: int | None = None) -> os.stat_result:
    with _errors_of(path):
        return _link_aware(os.lstat(_for_python(path), dir_fd=dir_fd))


def _link_aware(info: os.stat_result) -> os.stat_result:
    """Python reports only a symlink as a link, and a junction as a directory."""
    if not _win32.is_link_tag(info.st_reparse_tag):
        return info
    kind, (values, extra) = info.__reduce__()
    return kind((stat.S_IFLNK | stat.S_IMODE(info.st_mode), *values[1:]), extra)


class _Entry:
    """An os.DirEntry that reports every link as one."""

    def __init__(self, entry: os.DirEntry, directory: str) -> None:
        self._entry = entry
        self.name = entry.name
        self.path = os.path.join(directory, entry.name)

    def __fspath__(self) -> str:
        return self.path

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        with _errors_of(self.path):
            info = _link_aware(self._entry.stat(follow_symlinks=False))
            if follow_symlinks and stat.S_ISLNK(info.st_mode):
                return os.stat(self._entry.path)
        return info

    def is_symlink(self) -> bool:
        return stat.S_ISLNK(self.stat(follow_symlinks=False).st_mode)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._is(stat.S_ISDIR, follow_symlinks)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._is(stat.S_ISREG, follow_symlinks)

    def _is(self, kind: Callable[[int], bool], follow_symlinks: bool) -> bool:
        try:
            return kind(self.stat(follow_symlinks=follow_symlinks).st_mode)
        except FileNotFoundError:
            return False


@contextmanager
def scandir(path: str | os.PathLike) -> Iterator[Iterator[_Entry]]:
    with _errors_of(path):
        scan = os.scandir(_for_python(path))
    with scan:
        yield _entries(scan, os.fspath(path))


def _entries(scan: Iterator[os.DirEntry], directory: str) -> Iterator[_Entry]:
    while True:
        with _errors_of(directory):
            entry = next(scan, None)
        if entry is None:
            return
        yield _Entry(entry, directory)


def is_link(path: str | os.PathLike) -> bool:
    try:
        return stat.S_ISLNK(lstat(path).st_mode)
    except (OSError, ValueError):  # as os.path.islink
        return False


def readlink(path: str | os.PathLike) -> str:
    """The target without a `\\\\?\\` prefix, with `..` resolved by text, as Windows does it."""
    try:
        with _errors_of(path):
            target = os.path.normpath(_plain(os.readlink(_for_python(path))))
    except ValueError as error:  # a reparse point that Python cannot read
        if not is_link(path):
            raise _unreadable_link(errno.EINVAL, "not a link", path) from error
        raise _unreadable_link(errno.ENOTSUP, "Windows cannot follow this link", path) from error
    drive, root, _ = os.path.splitroot(target)
    if drive.endswith(":") and not root:
        why = "the target of this link depends on a current directory"
        raise _unreadable_link(errno.ENOTSUP, why, path)
    return target


def _unreadable_link(code: int, why: str, path: str | os.PathLike) -> OSError:
    return OSError(code, why, os.fspath(path))


# Where a path leads -----

_MOST_LINKS = 63  # Windows opens no path that goes through more reparse points


def leads_away(link: Path, root: Path) -> bool:
    path = _plain(_extended(link))
    return _beyond(path, _link_target, _place(str(root))) is not None


def _beyond(path: str, target_of: Callable[[str], str | None], home: str = "") -> str | None:
    """Where this plain path leaves `home`, a `_place`, or None if it stays there.

    It reads link by link, because an open would follow them all: a server that does not answer
    holds each open for 21 s.
    """
    for _ in range(_MOST_LINKS + 1):
        path = _by_share(path)
        if _place(path) != home:
            return path
        drive, root, rest = os.path.splitroot(path)
        at, names = drive + root, rest.split("\\")
        for index, name in enumerate(names):
            at = os.path.join(at, name)
            if target := target_of(at):
                break
        else:
            return None
        path = os.path.normpath(os.path.join(os.path.dirname(at), target, *names[index + 1 :]))
    return None  # Windows cannot open it either


def _link_target(path: str) -> str | None:
    try:
        return readlink(path) if is_link(path) else None
    except OSError:  # an open cannot follow it either
        return None


def _by_share(path: str) -> str:
    """The path with the share in place of a drive letter that stands for one."""
    drive = os.path.splitdrive(path)[0]
    share = _win32.share_of(drive) if drive.endswith(":") and _place(path) else None
    return share + path[len(drive) :] if share else path


def _place(path: str) -> str:
    """The share, or the drive that does not exist, on which a plain path starts, in lower case.

    Empty for a disk of this machine.
    """
    drive = os.path.splitdrive(path)[0]
    on_share = drive.startswith("\\\\") and not _is_volume(drive)
    return "" if not on_share and _win32.is_on_this_machine(drive) else drive.lower()


def _is_volume(drive: str) -> bool:
    return drive.lower().startswith(f"{_PREFIX}volume{{")


# Directories -----


class HandleDir:
    """A directory held by a handle that does not share the delete.

    While it is open, Windows refuses to rename or delete the directory and every one above it.
    An empty directory can still become a junction. So what opens or deletes an entry goes by the
    handle, which then leads nowhere. `lstat` and `names` go by the path: what they say may be
    wrong after such a change, but nothing outside is touched by it.
    """

    def __init__(self, handle: int, path: Path, real: str | None = None) -> None:
        """Take over the handle. `real` is the path without links, if it is known."""
        try:
            self._real = real or _win32.final_path(handle, path)
            self._fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            _win32.close(handle)
            raise
        self._handle = handle
        self.path = path

    @classmethod
    def at(cls, path: Path, seen: os.stat_result | None) -> Self | None:
        """Without `seen`, follow links in the path, and need no right to list the directory."""
        name, share = _extended(path), _win32.SHARE_READ_WRITE
        if seen is not None:
            opened = cls(_win32.open_handle(name, _TO_LIST, share, path), path)
            return opened._if_it_is(seen)
        opened = cls(_win32.open_handle(name, _TO_ENTER, share, path, follow=True), path)
        with opened._closed_on_error():
            if not stat.S_ISDIR(opened.stat().st_mode):
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
        return opened

    def open(self, name: str, seen: os.stat_result) -> Self | None:
        path, share = self.path / name, _win32.SHARE_READ_WRITE
        handle = _win32.open_handle(name, _TO_LIST, share, path, root=self._handle)
        return type(self)(handle, path, os.path.join(self._real, name))._if_it_is(seen)

    def _if_it_is(self, seen: os.stat_result) -> Self | None:
        """This directory if `seen` describes it. Otherwise close it and return None."""
        with self._closed_on_error():
            now, (_, tag) = self.stat(), _win32.attributes(self._handle)
        # A directory that became a junction keeps its file ID.
        if (now.st_dev, now.st_ino) == (seen.st_dev, seen.st_ino) and not _win32.is_link_tag(tag):
            return self
        self.close()
        return None

    @contextmanager
    def _closed_on_error(self) -> Iterator[None]:
        try:
            yield
        except BaseException:
            self.close()
            raise

    def stat(self) -> os.stat_result:
        """With the creation time as st_ctime, as lstat gives it. os.fstat gives the change time."""
        info = os.fstat(self._fd)
        kind, (values, extra) = info.__reduce__()
        created = {"st_ctime": info.st_birthtime, "st_ctime_ns": info.st_birthtime_ns}
        return kind((*values[:9], int(info.st_birthtime)), extra | created)

    def names(self) -> list[str]:
        with _errors_of(self.path):
            return os.listdir(self._real)

    def lstat(self, name: str) -> os.stat_result:
        path = os.path.normpath(os.path.join(self._real, name))
        shown = self.path / name
        _win32.encode_path(path, shown)  # refuses one that is too long. os.lstat gives a ValueError
        with _errors_of(shown):
            info = _link_aware(os.lstat(path))
        if info.st_ino == 0:  # Python may not open the entry, and took what the listing says
            with self._entry(name, _win32.READ_ATTRIBUTES):
                pass  # raises why: another process is deleting the entry
        return info

    def unlink(self, name: str) -> None:
        self._remove(name, is_directory=False)

    def rmdir(self, name: str) -> None:
        try:
            self._remove(name, is_directory=True)
        except OSError as error:
            if error.errno != errno.ENOTEMPTY or self._holds_an_entry(name):
                raise
            raise InUse(None, error.strerror, error.filename, error.winerror) from error

    def _holds_an_entry(self, name: str) -> bool:
        """Whether the directory `name` holds more than entries that another process has open.

        Without POSIX deletes, a deleted entry stays listed until the last handle on it closes.
        """
        child = self.open(name, self.lstat(name))
        if child is None:
            return True  # not the directory that was refused, so nothing is known of that one
        with child:
            missing = set()
            for entry in child.names():
                try:
                    child.lstat(entry)
                except InUse:  # being deleted
                    continue
                except FileNotFoundError:
                    missing.add(entry)
                else:
                    return True
            # Windows also says "not found" of a name that it lists and cannot look up.
            return bool(missing) and not missing.isdisjoint(child.names())

    def _remove(self, name: str, *, is_directory: bool) -> None:
        """Delete the entry through one handle, so that it cannot be swapped meanwhile."""
        shown = self.path / name
        with self._entry(name, _win32.DELETE | _win32.READ_ATTRIBUTES) as entry:
            attributes, tag = _win32.attributes(entry)
            found = attributes & _win32.ATTRIBUTE_DIRECTORY and not _win32.is_link_tag(tag)
            if bool(found) != is_directory:
                code = errno.ENOTDIR if is_directory else errno.EISDIR
                raise OSError(code, os.strerror(code), str(shown))
            try:
                self._delete(name, entry, attributes)
            except PermissionError as error:
                if error.winerror != _ACCESS_DENIED or not _is_known_to_be_used(entry, shown):
                    raise
                raise InUse(None, error.strerror, str(shown), error.winerror) from error

    def _delete(self, name: str, entry: int, attributes: int) -> None:
        """Delete the open `entry`. When it returns or raises, that is the only handle on it."""
        shown = self.path / name
        try:
            return _win32.delete(entry, shown)
        except PermissionError:
            # Where the attribute is ignored, it is not why, and it must not change.
            if not attributes & _win32.ATTRIBUTE_READONLY or _win32.ignores_read_only(entry):
                raise
        with self._entry(name, _win32.WRITE_ATTRIBUTES) as same:  # `entry` pins it
            _win32.set_attributes(same, attributes & ~_win32.ATTRIBUTE_READONLY, shown)
            try:
                _win32.delete(entry, shown)
            # Every hard link of a file shares the attribute, also one outside. No guarantee:
            # a kill or a lost connection skips this.
            finally:
                _win32.set_attributes(same, attributes, shown)

    def _entry(self, name: str, access: int) -> AbstractContextManager[int]:
        share, shown = _win32.SHARE_READ_WRITE, self.path / name
        return _win32.opened(name, access, share, shown, root=self._handle)

    def grant(self, name: str | None = None) -> None:
        """Nothing to do: the read-only attribute does not stop `unlink` or `rmdir`."""

    def rearm_atime(self, name: str, info: os.stat_result) -> bool:
        """Nothing to do: Windows records the next read."""
        return True

    def sync(self) -> None:
        """Nothing to do: NTFS logs the changes of its directories in order."""

    def close(self) -> None:
        os.close(self._fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _is_known_to_be_used(handle: int, shown: Path) -> bool:
    try:
        return bool(_win32.process_ids_using(handle, shown))
    except OSError:
        return False


def open_dir(
    path: Path, *, grantable: bool, seen: os.stat_result | None = None
) -> HandleDir | None:
    return HandleDir.at(Path(path), seen)


def writable(directory: Path) -> bool:
    """Try it, with a file and a directory that go at once. os.access does not read the ACL."""
    name = f".housekeeping-probe-{secrets.token_hex(8)}"
    with _win32.opened(
        _extended(directory), _TO_ENTER, _win32.SHARE_ALL, directory, follow=True
    ) as handle:
        try:
            for is_directory in (False, True):
                _win32.probe(handle, name, directory, is_directory=is_directory)
        except PermissionError:
            return False
    return True


# Moves -----


def move(src: Path, dst: Path) -> None:
    """Rename through a handle that shares nothing, so any other handle on src refuses it.

    Error 5 at the rename has two causes: something below src is open, or dst's directory takes no
    entries. Only the first one is InUse.
    """
    with _win32.opened(_extended(src), _win32.DELETE, 0, src) as handle:
        try:
            return _win32.rename(handle, _extended(dst), src)
        except PermissionError as error:
            if error.winerror != _ACCESS_DENIED or not writable(dst.parent):
                raise
            raise InUse(None, error.strerror, str(src), error.winerror) from error


move_back = move  # it never replaces anything


def sync_file(fd: int) -> None:
    os.fsync(fd)


# Access times -----


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    """Nothing to do, as in HandleDir.rearm_atime."""
    return True


def atime_tracked(path: Path) -> bool:
    """NTFS and ReFS have a setting each. Its lowest bit says that reads are not recorded.

    It says nothing about a volume on the network: there, the server decides.
    """
    with _win32.opened(
        _extended(path), _win32.READ_ATTRIBUTES, _win32.SHARE_ALL, path, follow=True
    ) as handle:
        if _place(_plain(_win32.final_path(handle, path))):
            return False
        file_system = _win32.volume(handle)[0]
    setting = _LAST_ACCESS_SETTING.get(file_system)
    if setting is None:
        return False
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _FILE_SYSTEM_KEY) as key:
        try:
            value, _ = winreg.QueryValueEx(key, setting)
        except FileNotFoundError:
            return False  # not known, so the idle rule must not count on it
    return not value & 1


@contextmanager
def read_quietly(path: Path) -> Iterator[int]:
    """An fd for reading, through a handle whose reads leave the atime.

    That needs the right to write the file's attributes. Without it, a read moves the atime.
    """
    with _reading(path, only_quietly=False) as fd:
        yield fd


@contextmanager
def _reading(path: str | os.PathLike, *, only_quietly: bool) -> Iterator[int]:
    """`read_quietly`. With `only_quietly`, a read that would move the atime is a PermissionError."""
    name, rights = _extended(path), _win32.READ_DATA | _win32.READ_ATTRIBUTES
    try:
        handle = _win32.open_file(name, rights | _win32.WRITE_ATTRIBUTES, path, create=False)
        quiet = True
    except PermissionError:
        if only_quietly:
            raise
        handle, quiet = _win32.open_file(name, rights, path, create=False), False
    try:
        if quiet:
            _win32.keep_access_time(handle, path)
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _win32.close(handle)
        raise
    try:
        yield fd
    finally:
        os.close(fd)  # and the handle


# Locks -----


@contextmanager
def try_lock(path: Path, *, create: bool = True) -> Iterator[bool]:
    """Yield False if another handle holds a lock on the file, else True. Never waits.

    False also for a file that a process keeps to itself. A missing file or parent is treated as on
    POSIX. The lock keeps every other handle from reading and writing the file, so nothing that runs
    under it may do either.
    """
    handle, usable = None, True
    try:
        handle = _win32.open_file(_extended(path), _win32.READ_DATA, path, create=create)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except InUse:
        usable = False
    if handle is None:
        yield usable
        return
    try:
        held = _win32.lock(handle, path)
        try:
            yield held
        finally:
            if held:
                _win32.unlock(handle, path)
    finally:
        _win32.close(handle)


# Loaded files -----

_IMAGE_START = b"MZ"  # Windows loads no program or DLL that starts otherwise
_ASKED_AT_ONCE = 8  # 4.5 to 9 times as fast as one; more gain little and load the virus scanner


def holds_loaded_file(path: Path) -> bool:
    """Ask Windows about each file. The names that it gives for the files of a process can be old
    ones, or those of another hard link.

    A file that a process mapped as data and closed is not looked for. Nor is a DLL in an alternate
    data stream (`a.txt:n.dll`): only the file's own contents are asked about.

    Raises InUse for an entry that is found and then gone: somebody changes the unit now, and a
    loaded file that was renamed has a name that no listing showed.
    """
    if _place(canonical(str(path))):
        return False
    try:
        mode = lstat(path).st_mode
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISDIR(mode):
            return not stat.S_ISLNK(mode) and bool(_users_of(path))
        with closing(_files_below(os.fspath(path))) as files:
            return _any_has_users(files)
    except FileNotFoundError as error:
        raise InUse(None, error.strerror, error.filename, error.winerror) from error


def _files_below(directory: str) -> Iterator[str]:
    """Every entry at any depth that is no directory and no link. What `is_own` names is left out."""
    pending = [directory]
    while pending:
        try:
            with scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink() or is_own(entry.name):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    else:
                        yield entry.path
        except _win32.InvalidName:  # listed, and no program can open it
            continue


def _any_has_users(files: Iterator[str]) -> bool:
    """Whether `_users_of` names a process for one of the files. It asks several at once.

    The first True or error ends it.

    A question about one name of a file counts the handle that another thread holds on another
    name. So where it names only this process, the file is asked again while no other is open.
    """
    own = os.getpid()
    with ThreadPoolExecutor(_ASKED_AT_ONCE) as pool:  # on every way out, it waits for its threads
        asked: dict[Future[tuple[int, ...]], str] = {}
        while True:
            for file in itertools.islice(files, _ASKED_AT_ONCE - len(asked)):
                asked[pool.submit(_users_of, file)] = file
            if not asked:
                return False
            done = wait(asked, return_when=FIRST_COMPLETED).done
            alone = []
            while done:
                for future in done:
                    file, users = asked.pop(future), future.result()
                    if any(user != own for user in users):
                        return True
                    if users:
                        alone.append(file)
                done = wait(asked).done if alone else ()
            if any(_users_of(file) for file in alone):
                return True


def _users_of(file: str | os.PathLike) -> tuple[int, ...]:
    """The processes that use the file. Empty, without asking, for a file that was read and that
    Windows cannot load.
    """
    try:
        with _reading(file, only_quietly=True) as fd:
            if os.read(fd, len(_IMAGE_START)) != _IMAGE_START:
                return ()
            return _win32.process_ids_using(msvcrt.get_osfhandle(fd), file)
    except _win32.InvalidName:
        return ()
    except FileNotFoundError:
        raise  # not the question below: it could be about a new file of that name
    except OSError:
        pass  # ask below, when the handle for reading, which would count, is closed
    name, rights = _extended(file), _win32.READ_ATTRIBUTES
    with _win32.opened(name, rights, _win32.SHARE_ALL, file) as handle:
        return _win32.process_ids_using(handle, file)


# The in-use snapshot -----


def used_paths() -> frozenset[str]:
    """Paths that processes of this user work in or name as arguments.

    Open files are left out, because `move` refuses a unit with one. Programs and DLLs are left
    to `holds_loaded_file`. One line is logged for each process of this user that denies access,
    and one for all whose owner is not known.
    """
    try:
        owner = psutil.Process().username()
    except (psutil.Error, OSError) as error:
        raise InUseUnknown(f"The name of this user is not known: {error}") from error
    snapshot = _Snapshot()
    blind = BlindSpots()
    for proc in psutil.process_iter():
        denied = Denials()
        if _belongs_to(proc, owner, denied):
            snapshot.add(proc, denied)
            cause = DENIES_ACCESS if denied.sources else None
            blind.record(proc, denied, unseen="working directory or arguments", cause=cause)
    blind.log_unknown()
    return frozenset(snapshot.found)


def _belongs_to(proc: psutil.Process, owner: str, denied: Denials) -> bool:
    """Whether the process runs as `owner`. Both names come from psutil, so they compare as text.

    An owner that is not known counts as yes and goes to `denied`. A gone process counts as no.
    """
    try:
        return proc.username() == owner
    except (*DENIED_BY_PSUTIL, OSError):  # OSError: the account was deleted
        denied.owner = True
        return True
    except SKIP:
        return False


class _Snapshot:
    """The used paths, in the form that `canonical` gives a unit.

    Nothing on the network is opened, see `_beyond`. So such a path goes in as text. Its unit
    matches only if the process spelled the path as it is on the disk, without a link or a short
    name.
    """

    def __init__(self) -> None:
        self.found: set[str] = set()
        self._done: set[tuple[Callable[[str], None], str]] = set()
        self._target = functools.cache(_link_target)

    def add(self, proc: psutil.Process, denied: Denials) -> None:
        self._each(self._directory, [call(proc, "cwd", denied)])
        self._each(self._argument, call(proc, "cmdline", denied) or ())

    def _each(self, add: Callable[[str], None], paths: Iterable[str | None]) -> None:
        """Many processes use the same path, and an open takes 2 ms."""
        for path in paths:
            if path and (add, path) not in self._done:
                self._done.add((add, path))
                add(path)

    def _directory(self, path: str) -> None:
        """The working directory. Reached by a link, it uses the link too."""
        self._argument(path)
        if path := _file_path(path):
            self.found.add(_beyond(path, self._target) or realpath(path))

    def _argument(self, path: str) -> None:
        """A path that exists. One on the network counts, because nobody looked."""
        # Win32 drops a dot or a space at the end of a name, and an extended path keeps it.
        for spelled in {path, os.path.abspath(path)} if _file_path(path) else ():
            if not (file := _file_path(spelled)):
                continue
            parent, name = os.path.split(file)
            # The last name may be a link, which is the unit.
            if beyond := _beyond(parent, self._target):
                self.found.add(os.path.join(beyond, name))
            elif known := _known_part(file):
                self.found.add(known)


def _known_part(path: str) -> str | None:
    """`canonical` of the path, or of the nearest one above it that Windows opens. None if missing.

    A unit at the path itself, or between the two, cannot be opened either, so `canonical` raises
    for it and it stays.
    """
    while True:
        try:
            lstat(path)
            return canonical(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            above = os.path.dirname(path)
            if above == path:
                return None
            path = above


def _file_path(path: str) -> str | None:
    """The plain form of an absolute path that can lead to a file, else None.

    None for a device, a pipe, and a path without a drive. An open of a pipe would take the place
    of its client.
    """
    path = os.path.normpath(path)
    if path.startswith(_DEVICE_PREFIX):  # `\\.\C:\x` is a file too
        path = _PREFIX + path.removeprefix(_DEVICE_PREFIX)
    path = _plain(path)
    drive, root, _ = os.path.splitroot(path)
    if not (drive and root) or (drive.startswith(_PREFIX) and not _is_volume(drive)):
        return None
    return path


# Chore processes -----


def woken_by_signals() -> AbstractContextManager[socket.socket]:
    return woken_through(_socket_pair)


def _socket_pair() -> tuple[socket.socket, socket.socket]:
    """Two sockets that are connected to each other. Raises OSError.

    Not socket.socketpair: on Windows its `accept` waits for ever when its connection fails.
    """
    with ExitStack() as stack:
        ours = stack.enter_context(socket.socket())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            ours.connect(listener.getsockname())  # needs no accept, and raises when it fails
            # The connection can still break. That makes `ours` readable: nobody writes to it yet.
            select.select([listener, ours], [], [])
            listener.setblocking(False)  # so with nothing to accept, it raises
            theirs = stack.enter_context(listener.accept()[0])
        theirs.setblocking(True)  # Windows gave it the mode of the listener
        if theirs.getpeername() != ours.getsockname():
            raise ConnectionError("Another program connected to the socket of the runner.")
        stack.pop_all()
        return theirs, ours


_CREATE_SUSPENDED = 0x4


@functools.cache
def _die_with_this_process() -> int:
    """Put this process, and so all that it starts, in a job that ends when this process does.

    Without it, a runner that is killed right after it made a chore would leave that chore behind.
    The handle stays open, because its close would end this process.
    """
    job = _win32.create_job()
    try:
        _win32.assign_to_job(job, _win32.current_process())
    except BaseException:
        _win32.close(job)
        raise
    return job


class ChoreProcess:
    """A chore in a job of its own, which no process of its tree can leave.

    When this process is killed, or ended by the close of its console, Windows only begins to end
    the tree. A lock that this process held can be free before the tree is gone.
    """

    def __init__(
        self, process: subprocess.Popen, job: int, signals: socket.socket,
        note: Callable[[Note], None], resources: ExitStack,
    ) -> None:  # fmt: skip
        self._process = process
        self._note = note
        self._job = job
        self._signals = signals
        self._resources = resources
        self._refused: dict[int, str] = {}

    @classmethod
    def start(
        cls, argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int,
        signals: socket.socket, note: Callable[[Note], None],
    ) -> Self:  # fmt: skip
        """Start the chore with no stdin, and stdout and stderr on `out`. Raises OSError.

        It runs once it is in its job. The new process group keeps Ctrl-C from it: the runner gets
        that, and kills the chore.
        """
        _die_with_this_process()
        flags = _CREATE_SUSPENDED | subprocess.CREATE_NEW_PROCESS_GROUP
        # Without the flag, the chore of a process without a console opens a window. With it, the chore
        # has a console of its own, so it could not write to an `out` that is the console of this one.
        if not _win32.has_console():
            flags |= subprocess.CREATE_NO_WINDOW
        with ExitStack() as stack:
            job = _win32.create_job()
            stack.callback(_win32.close, job)
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=cwd, env=env,
                creationflags=flags,
            )  # fmt: skip
            try:
                _win32.assign_to_job(job, int(process._handle))
                _resume(process.pid)
            except BaseException:
                process.kill()
                process.wait()
                raise
            return cls(process, job, signals, note, stack.pop_all())

    def wait(self, timeout: float) -> None:
        """Return once the chore has ended. Raises subprocess.TimeoutExpired when it runs longer.

        A signal ends the wait when its handler raises.
        """
        if not ends_within(timeout, int(self._process._handle), self._signals):
            raise subprocess.TimeoutExpired(self._process.args, timeout)

    def finish(self) -> int:
        """The exit code of the chore, which has ended. What it left running is killed as by
        `kill_tree`, but an error of the system is raised.
        """
        self._end_tree()
        return self._process.returncode

    def kill_tree(self) -> None:
        """Kill the tree. Returns when every process of it that this user may open has ended, with
        its files and locks free.

        `note` gets the names of the others. A process that cannot end, for example one that a
        driver holds, keeps this from returning, and a signal does not change that. An error of the
        system goes to `note`. The chore may then still run, until Windows has ended what was in its
        job.
        """
        try:
            self._end_tree()
        except OSError as error:
            problem = "The runner cannot see the end of the chore, which may still run"
            self._note(Note(logging.ERROR, f"{problem}: {error}"))

    def _end_tree(self) -> None:
        try:
            self._end_all(self._job)
        finally:
            self._resources.close()

    def _end_all(self, job: int) -> None:
        """A process that is ending is not on the list of the job. So all processes of the system
        are looked at too. A process that was killed while it started another one can leave that one
        in the job, so it goes on until the list has none that can be opened.
        """
        looked = False
        while True:
            with ExitStack() as handles:  # held, so that no other process gets the same ID
                listed = [
                    process
                    for pid in _win32.process_ids_in(job)
                    if pid != self._process.pid  # its handle is there, whatever it denies
                    if (process := self._opened(pid, job, handles))
                ]
                if looked and not listed:
                    return
                _win32.terminate_job(job)
                self._process.wait()
                for process in listed:
                    _win32.wait_for_end(process)
            for pid in psutil.pids():
                with suppress(PermissionError), _win32.process_in_job(pid, job) as process:
                    if process:
                        _win32.wait_for_end(process)
            looked = True

    def _opened(self, pid: int, job: int, handles: ExitStack) -> int | None:
        """A handle on a process from the list of the job. `note` gets one that refuses."""
        try:
            return handles.enter_context(_win32.process_in_job(pid, job))
        except PermissionError:
            with suppress(psutil.NoSuchProcess):
                name = command(psutil.Process(pid))
                if self._refused.get(pid) != name:  # it is on the list of each round
                    self._refused[pid] = name
                    problem = "The runner cannot see the end of a process that denies access"
                    self._note(Note(logging.WARNING, f"{problem}: {name} ({pid})"))
            return None


def _resume(pid: int) -> None:
    try:
        psutil.Process(pid).resume()
    except psutil.Error as error:
        raise OSError(f"the new process cannot run: {error}") from error


def raise_file_limit() -> list[Note]:
    """Nothing to do: Windows has no such limit for a process."""
    return []
