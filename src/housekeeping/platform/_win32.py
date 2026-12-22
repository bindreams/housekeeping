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
from pathlib import Path
from typing import Any

from housekeeping.platform._common import InUse

# Access rights
LIST_DIRECTORY = 0x1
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

_OPEN, _CREATE = 1, 2  # CreateDisposition
_DIRECTORY_FILE = 0x1
_SYNCHRONOUS_IO_NONALERT = 0x20
_NON_DIRECTORY_FILE = 0x40
_DELETE_ON_CLOSE = 0x1000
_OPEN_FOR_BACKUP_INTENT = 0x4000  # as CreateFileW's FILE_FLAG_BACKUP_SEMANTICS
_OPEN_REPARSE_POINT = 0x200000
_CASE_INSENSITIVE = 0x40

_STATUS_SHARING_VIOLATION = 0xC0000043
_STATUS_DELETE_PENDING = 0xC0000056
_FILE_NOT_FOUND = 2
_SHARING_VIOLATION = 32
INVALID_NAME = 123
_NO_MORE_FILES = 18
_MORE_DATA = 234

_BASIC_INFO, _RENAME_INFO, _DISPOSITION_INFO = 0, 3, 4  # FILE_INFO_BY_HANDLE_CLASS
_ATTRIBUTE_TAG_INFO, _DISPOSITION_INFO_EX = 9, 21
_DISPOSITION_DELETE, _DISPOSITION_POSIX_SEMANTICS = 0x1, 0x2
_DISPOSITION_IGNORE_READONLY = 0x10
_FIRST_BUILD_TO_IGNORE_READONLY = 17763  # Windows 10 1809, as WinBase.h states
_SUPPORTS_POSIX_UNLINK_RENAME = 0x400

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


class _RenameInfo(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", wintypes.DWORD),
        ("RootDirectory", wintypes.HANDLE),
        ("FileNameLength", wintypes.DWORD),
        ("FileName", wintypes.WCHAR * 1),
    ]


_ntdll = ctypes.WinDLL("ntdll")
_NtCreateFile = _ntdll.NtCreateFile
_NtCreateFile.restype = wintypes.ULONG
_NtCreateFile.argtypes = [
    ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, ctypes.POINTER(_ObjectAttributes),
    ctypes.POINTER(_IoStatusBlock), wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG,
    wintypes.ULONG, wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG,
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
_kernel32.FindFirstVolumeW.restype = wintypes.HANDLE
_kernel32.FindFirstVolumeW.argtypes = [wintypes.LPWSTR, wintypes.DWORD]
_kernel32.FindNextVolumeW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD]
_kernel32.FindVolumeClose.argtypes = [wintypes.HANDLE]
_kernel32.GetVolumePathNamesForVolumeNameW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
]  # fmt: skip


def error(code: int, path: str | os.PathLike | None = None) -> OSError:
    """The OSError of a Windows error code. Python picks its subclass and errno.

    A name that Windows cannot hold does not exist, so its error is FileNotFoundError.
    """
    if code == INVALID_NAME:
        code = _FILE_NOT_FOUND
    return OSError(None, ctypes.FormatError(code).strip(), path and os.fspath(path), code)


def _check(done: int, path: str | os.PathLike | None = None) -> None:
    if not done:
        raise error(ctypes.get_last_error(), path)


def _query_failed(what: str, code: int) -> OSError:
    """For a query that is not about an entry: neither FileNotFoundError nor InUse, whatever the code."""
    return OSError(errno.EIO, f"{what}: {ctypes.FormatError(code).strip()}")


def encode_path(path: str, shown: str | os.PathLike) -> bytes:
    """The path as Windows reads it. Only the length of this counts, not that of the string:
    a character above U+FFFF takes two units.

    Raises ENAMETOOLONG where the length field of a call would wrap, and name another path.
    """
    data = path.encode("utf-16-le", "surrogatepass")  # a name may hold half of a pair
    if len(data) > 2 * _MAX_PATH_LENGTH:
        raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), os.fspath(shown))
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
    options = 0 if follow else _OPEN_REPARSE_POINT
    return _nt_create(name, access, share, shown, root, _OPEN, options)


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
    options = _DELETE_ON_CLOSE | (_DIRECTORY_FILE if is_directory else _NON_DIRECTORY_FILE)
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
        options | _OPEN_FOR_BACKUP_INTENT | _SYNCHRONOUS_IO_NONALERT, None, 0,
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
    _check(
        _kernel32.GetFileInformationByHandleEx(
            handle, kind, ctypes.byref(info), ctypes.sizeof(info)
        )
    )
    return info


def set_attributes(handle: int, value: int, shown: str | os.PathLike) -> None:
    info = _BasicInfo(FileAttributes=value or _ATTRIBUTE_NORMAL)  # 0: leave them as they are
    _set(handle, _BASIC_INFO, info, shown)


def is_link_tag(tag: int) -> bool:
    return bool(tag & _NAME_SURROGATE)


def final_path(handle: int) -> str:
    """The path of the open object, without links, as on disk. It starts with `\\\\?\\`.

    A failure is never FileNotFoundError: the object exists.
    """
    buffer = ctypes.create_unicode_buffer(_MAX_PATH_LENGTH + 1)
    if not _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0):
        raise _query_failed("no path leads to an open file", ctypes.get_last_error())
    return buffer.value


def volume(handle: int) -> tuple[str, int]:
    """The name of the file system that holds the open object, and its flags."""
    flags, name = wintypes.DWORD(), ctypes.create_unicode_buffer(261)
    _check(
        _kernel32.GetVolumeInformationByHandleW(
            handle, None, 0, None, None, ctypes.byref(flags), name, len(name)
        )
    )
    return name.value, flags.value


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


# Volumes -----

_NO_VOLUME_LIST = "the mount points are not known"


def volume_paths() -> list[Path]:
    """The root of every drive letter and mounted folder, for each local volume.

    A volume that vanishes between the calls fails the list, as any failure does: Windows gives the
    same codes for both. The error is never FileNotFoundError or InUse, which are about an entry.
    """
    name = ctypes.create_unicode_buffer(261)
    search = _kernel32.FindFirstVolumeW(name, len(name))
    if search == wintypes.HANDLE(-1).value:
        raise _query_failed(_NO_VOLUME_LIST, ctypes.get_last_error())
    found: list[Path] = []
    try:
        while True:
            found += map(Path, _paths_of(name.value))
            if not _kernel32.FindNextVolumeW(search, name, len(name)):
                if (code := ctypes.get_last_error()) != _NO_MORE_FILES:
                    raise _query_failed(_NO_VOLUME_LIST, code)
                return found
    finally:
        _kernel32.FindVolumeClose(search)


def _paths_of(volume_name: str) -> list[str]:
    size = wintypes.DWORD(261)
    while True:  # until the list fits; it can grow between two calls
        buffer = ctypes.create_unicode_buffer(size.value)
        if _kernel32.GetVolumePathNamesForVolumeNameW(
            volume_name, buffer, len(buffer), ctypes.byref(size)
        ):
            return [path for path in buffer[:].split("\0") if path]
        if (code := ctypes.get_last_error()) != _MORE_DATA:
            raise _query_failed(f"{_NO_VOLUME_LIST}, at {volume_name}", code)
