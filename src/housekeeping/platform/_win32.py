"""The Windows calls that the driver needs and Python does not offer.

Handles are opened with NtCreateFile, because CreateFileW cannot open an entry relative to an open
directory, and reports a file that another process is deleting as "access denied".
"""

import ctypes
import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any

from housekeeping.platform._common import InUse

# Access rights
READ_DATA = LIST_DIRECTORY = 0x1  # one bit, for a file and for a directory
TRAVERSE = 0x20
READ_ATTRIBUTES = 0x80
WRITE_ATTRIBUTES = 0x100
DELETE = 0x10000
_SYNCHRONIZE = 0x100000

SHARE_READ_WRITE = 0x3
SHARE_ALL = 0x7

ATTRIBUTE_READONLY = 0x1
ATTRIBUTE_DIRECTORY = 0x10
_ATTRIBUTE_NORMAL = 0x80
_ATTRIBUTE_REPARSE_POINT = 0x400
_NAME_SURROGATE = 0x20000000  # the bit that IsReparseTagNameSurrogate tests

_OPEN, _CREATE, _OPEN_IF = 1, 2, 3  # CreateDisposition
_DIRECTORY_FILE = 0x1
_SYNCHRONOUS_IO_NONALERT = 0x20
_NON_DIRECTORY_FILE = 0x40
_DELETE_ON_CLOSE = 0x1000
_OPEN_FOR_BACKUP_INTENT = 0x4000  # as CreateFileW's FILE_FLAG_BACKUP_SEMANTICS
_OPEN_REPARSE_POINT = 0x200000
_CASE_INSENSITIVE = 0x40

_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_STATUS_SHARING_VIOLATION = 0xC0000043
_STATUS_DELETE_PENDING = 0xC0000056
_FILE_NOT_FOUND = 2
_SHARING_VIOLATION = 32
_LOCK_VIOLATION = 33
_NO_SUCH_PROCESS = 87  # what OpenProcess gives: ERROR_INVALID_PARAMETER
INVALID_NAME = 123
PATH_TOO_LONG = 206
_MORE_DATA = 234
LINK_LOOP = 1921  # ERROR_CANT_RESOLVE_FILENAME

_BASIC_INFO, _RENAME_INFO, _DISPOSITION_INFO = 0, 3, 4  # FILE_INFO_BY_HANDLE_CLASS
_ATTRIBUTE_TAG_INFO, _DISPOSITION_INFO_EX = 9, 21
_DISPOSITION_DELETE, _DISPOSITION_POSIX_SEMANTICS = 0x1, 0x2
_DISPOSITION_IGNORE_READONLY = 0x10
_FIRST_BUILD_TO_IGNORE_READONLY = 17763  # Windows 10 1809, as WinBase.h states
_SUPPORTS_POSIX_UNLINK_RENAME = 0x400

_PROCESS_IDS_USING_FILE = 47  # FILE_INFORMATION_CLASS

_LOCK_FAIL_IMMEDIATELY, _LOCK_EXCLUSIVE = 0x1, 0x2
_DWORD_MAX = 0xFFFFFFFF
_ON_THIS_MACHINE = (2, 3, 5, 6)  # GetDriveTypeW: removable, fixed, CD-ROM, RAM disk

_JOB_PROCESS_IDS, _JOB_EXTENDED_LIMITS = 3, 9  # JOBOBJECTINFOCLASS
_JOB_KILL_ON_CLOSE = 0x2000
_QUERY_LIMITED_INFORMATION = 0x1000  # of a process
_INFINITE = _WAIT_FAILED = 0xFFFFFFFF

_MAX_PATH_LENGTH = 32767  # in units of UTF-16: what a UNICODE_STRING holds


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_char_p),  # UTF-16
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", wintypes.HANDLE),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", wintypes.LPVOID),
        ("SecurityQualityOfService", wintypes.LPVOID),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]


class _BasicInfo(ctypes.Structure):
    _fields_ = [
        ("Times", ctypes.c_longlong * 4),  # 0: leave the time as it is
        ("FileAttributes", wintypes.DWORD),
    ]


class _AttributeTagInfo(ctypes.Structure):
    _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


class _Overlapped(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


class _ProcessIds(ctypes.Structure):
    _fields_ = [("Count", wintypes.ULONG), ("First", ctypes.c_size_t)]


class _RenameInfo(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", wintypes.DWORD),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.DWORD),
        ("FileName", wintypes.WCHAR * 1),
    ]


class _JobProcessIds(ctypes.Structure):
    _fields_ = [
        ("Assigned", wintypes.DWORD),
        ("Count", wintypes.DWORD),
        ("First", ctypes.c_size_t),
    ]


class _JobLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION"""

    _fields_ = [
        ("Times", ctypes.c_longlong * 2),
        ("LimitFlags", wintypes.DWORD),
        ("WorkingSet", ctypes.c_size_t * 2),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("Classes", wintypes.DWORD * 2),
        ("IoCounters", ctypes.c_ulonglong * 6),
        ("Memory", ctypes.c_size_t * 4),
    ]


_ntdll = ctypes.WinDLL("ntdll")
_NtCreateFile = _ntdll.NtCreateFile
_NtCreateFile.restype = wintypes.ULONG
_NtCreateFile.argtypes = [
    ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(_ObjectAttributes),
    ctypes.POINTER(_IoStatusBlock), wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
    wintypes.ULONG, wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG,
]  # fmt: skip
_NtQueryInformationFile = _ntdll.NtQueryInformationFile
_NtQueryInformationFile.restype = wintypes.ULONG
_NtQueryInformationFile.argtypes = [
    wintypes.HANDLE, ctypes.POINTER(_IoStatusBlock), wintypes.LPVOID, wintypes.ULONG, ctypes.c_int,
]  # fmt: skip
_RtlNtStatusToDosError = _ntdll.RtlNtStatusToDosError
_RtlNtStatusToDosError.restype = wintypes.ULONG
_RtlNtStatusToDosError.argtypes = [wintypes.ULONG]

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.GetFileInformationByHandleEx.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
]  # fmt: skip
_kernel32.SetFileInformationByHandle.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
]  # fmt: skip
_kernel32.GetFinalPathNameByHandleW.argtypes = [
    wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
]  # fmt: skip
_kernel32.GetVolumeInformationByHandleW.argtypes = [
    wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
    wintypes.LPVOID, wintypes.LPWSTR, wintypes.DWORD,
]  # fmt: skip
_kernel32.SetFileTime.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 3]
_kernel32.LockFileEx.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    ctypes.POINTER(_Overlapped),
]  # fmt: skip
_kernel32.UnlockFileEx.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_Overlapped),
]  # fmt: skip
_kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
]  # fmt: skip
_kernel32.QueryInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
]  # fmt: skip
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.IsProcessInJob.argtypes = [
    wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL),
]  # fmt: skip
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_mpr = ctypes.WinDLL("mpr")
_mpr.WNetGetConnectionW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]  # fmt: skip


class InvalidName(FileNotFoundError):
    """Windows refuses the name itself, so no program can open an entry by it."""


def error(code: int, path: str | os.PathLike | None = None) -> OSError:
    """The OSError of a Windows error code. Python picks its subclass and errno.

    A name that Windows cannot hold does not exist, so its error is InvalidName, a
    FileNotFoundError. A path that is too long says nothing about the entry. Python would make that
    one FileNotFoundError too. A loop of links gets ELOOP, as on POSIX.
    """
    if code == PATH_TOO_LONG:
        return _path_too_long(path)
    if code == LINK_LOOP:
        return OSError(errno.ELOOP, os.strerror(errno.ELOOP), path and os.fspath(path))
    kind = OSError
    if code == INVALID_NAME:
        kind, code = InvalidName, _FILE_NOT_FOUND
    return kind(None, ctypes.FormatError(code).strip(), path and os.fspath(path), code)


def _path_too_long(path: str | os.PathLike | None) -> OSError:
    why = os.strerror(errno.ENAMETOOLONG)
    return OSError(errno.ENAMETOOLONG, why, path and os.fspath(path))


def _check(done: int, path: str | os.PathLike | None = None) -> None:
    if not done:
        raise error(ctypes.get_last_error(), path)


def _query_failed(
    what: str, shown: str | os.PathLike | None = None, code: int | None = None
) -> OSError:
    """For a query about an open object: it exists, so never FileNotFoundError, whatever the code."""
    why = ctypes.FormatError(ctypes.get_last_error() if code is None else code).strip()
    return OSError(errno.EIO, f"{what}: {why}", shown and os.fspath(shown))


def encode_path(path: str, shown: str | os.PathLike) -> bytes:
    """The path as Windows reads it. Only the length of this counts, not that of the string:
    a character above U+FFFF takes two units.

    Raises ENAMETOOLONG where the length field of a call would wrap, and name another path.
    """
    data = path.encode("utf-16-le", "surrogatepass")  # a name may hold half of a pair
    if len(data) > 2 * _MAX_PATH_LENGTH:
        raise _path_too_long(shown)
    return data


# Handles -----


def open_handle(
    name: str,
    access: int,
    share: int,
    shown: str | os.PathLike,
    *,
    root: int | None = None,
    follow: bool = False,
) -> int:
    """Open a file or a directory. The caller closes the handle.

    `name` is a path that starts with `\\\\?\\`, or an entry of the open directory `root`. A link
    at the name is opened itself, unless `follow`. A root that has become a junction leads
    nowhere: the call fails. `shown` is the path for the error. Raises InUse when another
    process does not share the entry, or is deleting it.
    """
    options = _OPEN_FOR_BACKUP_INTENT | (0 if follow else _OPEN_REPARSE_POINT)
    return _nt_create(name, access, share, shown, root, _OPEN, options)


def open_file(name: str, access: int, shown: str | os.PathLike, *, create: bool) -> int:
    """Open a file, following links, and share everything. The caller closes the handle.

    A missing one is made with `create`. A directory is refused with PermissionError. Without the
    backup intent of `open_handle`, which lets an administrator read a file that another process
    keeps to itself.
    """
    disposition = _OPEN_IF if create else _OPEN
    return _nt_create(name, access, SHARE_ALL, shown, None, disposition, _NON_DIRECTORY_FILE)


@contextmanager
def opened(*args, **kwargs) -> Iterator[int]:
    handle = open_handle(*args, **kwargs)
    try:
        yield handle
    finally:
        close(handle)


def close(handle: int) -> None:
    _kernel32.CloseHandle(handle)


def probe(directory: int, name: str, shown: str | os.PathLike, *, is_directory: bool) -> None:
    """Create an entry that goes with its only handle, so also when this process is killed."""
    options = _OPEN_FOR_BACKUP_INTENT | _DELETE_ON_CLOSE
    options |= _DIRECTORY_FILE if is_directory else _NON_DIRECTORY_FILE
    close(_nt_create(name, DELETE, SHARE_ALL, shown, directory, _CREATE, options))


def _nt_create(
    name: str,
    access: int,
    share: int,
    shown: str | os.PathLike,
    root: int | None,
    disposition: int,
    options: int,
) -> int:
    assert name  # an empty name would open the root itself
    if root is None:
        name = f"\\??\\{name.removeprefix('\\\\?\\')}"
    data = encode_path(name, shown)
    text = _UnicodeString(len(data), len(data), data)
    attributes = _ObjectAttributes(
        ctypes.sizeof(_ObjectAttributes), root, ctypes.pointer(text), _CASE_INSENSITIVE, None, None
    )
    handle = wintypes.HANDLE()
    status = _NtCreateFile(
        ctypes.byref(handle), access | _SYNCHRONIZE, ctypes.byref(attributes),
        ctypes.byref(_IoStatusBlock()), None, 0, share, disposition,
        options | _SYNCHRONOUS_IO_NONALERT, None, 0,
    )  # fmt: skip
    if status in (_STATUS_SHARING_VIOLATION, _STATUS_DELETE_PENDING):
        why = ctypes.FormatError(_SHARING_VIOLATION).strip()
        raise InUse(None, why, os.fspath(shown), _SHARING_VIOLATION)
    if status:
        raise error(_RtlNtStatusToDosError(status), shown)
    return handle.value


# What a handle tells and changes -----


def attributes(handle: int) -> tuple[int, int]:
    """The file attributes and the reparse tag, 0 when it is no reparse point."""
    found = _get(handle, _BASIC_INFO, _BasicInfo()).FileAttributes
    if not found & _ATTRIBUTE_REPARSE_POINT:  # exFAT and FAT have no tags, and refuse to tell one
        return found, 0
    info = _get(handle, _ATTRIBUTE_TAG_INFO, _AttributeTagInfo())
    return info.FileAttributes, info.ReparseTag


def _get[T: ctypes.Structure](handle: int, kind: int, info: T) -> T:
    if not _kernel32.GetFileInformationByHandleEx(
        handle, kind, ctypes.byref(info), ctypes.sizeof(info)
    ):
        raise _query_failed("the attributes of an open entry are not known")
    return info


def set_attributes(handle: int, value: int, shown: str | os.PathLike) -> None:
    info = _BasicInfo(FileAttributes=value or _ATTRIBUTE_NORMAL)  # 0: leave them as they are
    _set(handle, _BASIC_INFO, info, shown)


def is_link_tag(tag: int) -> bool:
    return bool(tag & _NAME_SURROGATE)


def final_path(handle: int, shown: str | os.PathLike) -> str:
    """The path of the open object, without links, as on disk. It starts with `\\\\?\\`."""
    buffer = ctypes.create_unicode_buffer(_MAX_PATH_LENGTH + 1)
    if not _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
        raise _query_failed("no path leads to it, and its volume may have no drive letter", shown)
    return buffer.value


def volume(handle: int) -> tuple[str, int]:
    """The name of the file system that holds the open object, and its flags."""
    flags, name = wintypes.DWORD(), ctypes.create_unicode_buffer(261)
    if not _kernel32.GetVolumeInformationByHandleW(
        handle, None, 0, None, None, ctypes.byref(flags), name, len(name)
    ):
        raise _query_failed("the file system of an open entry is not known")
    return name.value, flags.value


def process_ids_using(handle: int, shown: str | os.PathLike) -> tuple[int, ...]:
    """The processes that have the open file loaded, mapped or open, by any of its names.

    This handle does not count. Every other one does, also one of this process.
    """
    size = 1024
    while True:
        buffer = ctypes.create_string_buffer(size)
        status = _NtQueryInformationFile(
            handle, ctypes.byref(_IoStatusBlock()), buffer, size, _PROCESS_IDS_USING_FILE
        )
        if status != _STATUS_INFO_LENGTH_MISMATCH:
            break
        size *= 2
    if status:
        code = _RtlNtStatusToDosError(status)
        raise _query_failed("the processes that use a file are not known", shown, code)
    count = _ProcessIds.from_buffer(buffer).Count
    return tuple((ctypes.c_size_t * count).from_buffer(buffer, _ProcessIds.First.offset))


def keep_access_time(handle: int, shown: str | os.PathLike) -> None:
    """Reads through this handle leave the access time. The handle needs WRITE_ATTRIBUTES."""
    never = wintypes.FILETIME(_DWORD_MAX, _DWORD_MAX)
    _check(_kernel32.SetFileTime(handle, None, ctypes.byref(never), None), shown)


def lock(handle: int, shown: str | os.PathLike) -> bool:
    """Take an exclusive lock on every byte, as Rust's File::lock. False if another handle has one.

    Never waits. Until `unlock`, no other handle can read or write the file. Its open and its
    delete go on. The handle needs READ_DATA.
    """
    flags = _LOCK_EXCLUSIVE | _LOCK_FAIL_IMMEDIATELY
    start = _Overlapped()
    if _kernel32.LockFileEx(handle, flags, 0, _DWORD_MAX, _DWORD_MAX, ctypes.byref(start)):
        return True
    if ctypes.get_last_error() == _LOCK_VIOLATION:
        return False
    raise error(ctypes.get_last_error(), shown)


def unlock(handle: int, shown: str | os.PathLike) -> None:
    """Free the lock now. After a close alone, Windows frees it when it gets to it."""
    start = _Overlapped()
    _check(_kernel32.UnlockFileEx(handle, 0, _DWORD_MAX, _DWORD_MAX, ctypes.byref(start)), shown)


def rename(handle: int, target: str, shown: str | os.PathLike) -> None:
    """Move the open object to a path where nothing stands. The handle needs DELETE."""
    data = encode_path(target, shown)
    start = _RenameInfo.FileName.offset
    buffer = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(data))
    info = _RenameInfo.from_buffer(buffer)
    info.ReplaceIfExists = False
    info.FileNameLength = len(data)
    ctypes.memmove(ctypes.addressof(buffer) + start, data, len(data))
    _set(handle, _RENAME_INFO, buffer, shown)


def delete(handle: int, shown: str | os.PathLike) -> None:
    """Delete the open object once the handle closes. The handle needs DELETE, and no other right.
    For a read-only object, newer updates of Windows also want an ACL that allows WRITE_ATTRIBUTES.

    Where the file system can, the name goes even if another process still has the object open.
    Where `ignores_read_only` is False, a read-only object is refused with PermissionError.
    """
    if flags := _extended_disposition(handle):
        _set(handle, _DISPOSITION_INFO_EX, wintypes.DWORD(flags), shown)
    else:
        _set(handle, _DISPOSITION_INFO, wintypes.BOOLEAN(True), shown)


def ignores_read_only(handle: int) -> bool:
    """Whether `delete` takes a read-only object as it is."""
    return bool(_extended_disposition(handle) & _DISPOSITION_IGNORE_READONLY)


def _extended_disposition(handle: int) -> int:
    """The flags of the newer delete request, or 0 where the file system has only the older one."""
    if not volume(handle)[1] & _SUPPORTS_POSIX_UNLINK_RENAME:
        return 0
    flags = _DISPOSITION_DELETE | _DISPOSITION_POSIX_SEMANTICS
    if sys.getwindowsversion().build >= _FIRST_BUILD_TO_IGNORE_READONLY:
        flags |= _DISPOSITION_IGNORE_READONLY
    return flags


def _set(handle: int, kind: int, info: Any, shown: str | os.PathLike) -> None:
    _check(
        _kernel32.SetFileInformationByHandle(handle, kind, ctypes.byref(info), ctypes.sizeof(info)),
        shown,
    )


# Drives -----


def is_on_this_machine(drive: str) -> bool:
    """Whether the drive, `X:` or a volume, is a disk here. It asks nothing of a server."""
    return _kernel32.GetDriveTypeW(f"{drive}\\") in _ON_THIS_MACHINE


def share_of(drive: str) -> str | None:
    """The `\\\\server\\share` that a drive letter stands for, from the list of connections."""
    buffer = ctypes.create_unicode_buffer(_MAX_PATH_LENGTH + 1)
    length = wintypes.DWORD(len(buffer))
    if _mpr.WNetGetConnectionW(drive, buffer, ctypes.byref(length)):
        return None
    return buffer.value


# Jobs -----


def create_job() -> int:
    """A job whose processes die when its last handle closes. The caller closes the handle."""
    job = _kernel32.CreateJobObjectW(None, None)
    _check(job)
    limits = _JobLimits(LimitFlags=_JOB_KILL_ON_CLOSE)
    try:
        _check(
            _kernel32.SetInformationJobObject(
                job, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
        )
    except BaseException:
        close(job)
        raise
    return job


def assign_to_job(job: int, process: int) -> None:
    """Put the process of this handle in the job, for good. What it starts later is in it too."""
    _check(_kernel32.AssignProcessToJobObject(job, process))


def current_process() -> int:
    """A handle that needs no close."""
    return _kernel32.GetCurrentProcess()


def terminate_job(job: int) -> None:
    """Begin to end every process of the job. It does not wait."""
    _check(_kernel32.TerminateJobObject(job, 1))


def process_ids_in(job: int) -> tuple[int, ...]:
    """The processes of the job that run. One that is ending is no longer among them, although it
    can still hold files and locks.
    """
    size = 1024
    while True:
        buffer = ctypes.create_string_buffer(size)
        if _kernel32.QueryInformationJobObject(job, _JOB_PROCESS_IDS, buffer, size, None):
            break
        _check(ctypes.get_last_error() == _MORE_DATA)
        size *= 2
    count = _JobProcessIds.from_buffer(buffer).Count
    return tuple((ctypes.c_size_t * count).from_buffer(buffer, _JobProcessIds.First.offset))


@contextmanager
def process_in_job(pid: int, job: int) -> Iterator[int | None]:
    """A handle on the process, or None when it is gone or not in the job.

    PermissionError for a process that this user may not open, whether or not it is in the job.
    """
    process = _kernel32.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        _check(ctypes.get_last_error() == _NO_SUCH_PROCESS)
        yield None
        return
    try:
        belongs = wintypes.BOOL()
        _check(_kernel32.IsProcessInJob(process, job, ctypes.byref(belongs)))
        yield process if belongs else None
    finally:
        close(process)


def wait_for_end(process: int) -> None:
    """Wait until the process is gone, with every handle of it closed."""
    _check(_kernel32.WaitForSingleObject(process, _INFINITE) != _WAIT_FAILED)


def has_console() -> bool:
    """Whether this process has a console, with a window or without one."""
    return bool(_kernel32.GetConsoleCP())
