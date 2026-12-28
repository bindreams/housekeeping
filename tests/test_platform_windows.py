"""The Windows driver, on the real file system."""

import _winapi
import ctypes
import errno
import itertools
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from conftest import (
    SHARE,
    _windows_handle,
    before,
    child,
    dir_type,
    dll_in,
    handles,
    hold_lock,
    loading,
    long_path,
    names_that_say_little,
    set_times,
    unlistable,
)

from housekeeping import TRACKED, names, platform, trash, units
from housekeeping.config import Config
from housekeeping.evidence import look
from housekeeping.files import read_foreign
from housekeeping.inuse import in_use, used_paths
from housekeeping.platform import InUse, InUseUnknown, _win32, _windows
from housekeeping.reap import Context, reap
from housekeeping.references import Archives, Doubt
from housekeeping.state import State
from housekeeping.trash import Leftover, Vanished, purge, remove
from housekeeping.units import Group

pytestmark = pytest.mark.windows

READ, LIST_DIRECTORY = 0x80000000, 0x1
GENERIC_WRITE = 0x40000000
OPEN_REPARSE_POINT = 0x00200000
READ_ONLY = stat.FILE_ATTRIBUTE_READONLY
HEX16 = "0123456789abcdef"


def make_tree(root: Path) -> Path:
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "file").write_text("x")
    (root / "top").write_text("y")
    return root


def is_whole(root: Path) -> bool:
    return (root / "a" / "b" / "file").read_text() == "x" and (root / "top").read_text() == "y"


def literal(path: Path, *names: str) -> str:
    """The path with names that Win32 would change: a dot or a space at the end, `nul`."""
    return "\\".join([f"\\\\?\\{path}", *names])


def junction(link: Path, target: Path) -> Path:
    _winapi.CreateJunction(str(target), str(link))
    return link


def make_junction_of(directory: Path, target: Path | str) -> None:
    """Turn an existing empty directory into a junction. It keeps its file ID."""
    names = [f"\\??\\{target}".encode("utf-16-le"), str(target).encode("utf-16-le")]
    paths = names[0] + b"\0\0" + names[1] + b"\0\0"
    data = struct.pack("<4H", 0, len(names[0]), len(names[0]) + 2, len(names[1])) + paths
    set_reparse_data(directory, 0xA0000003, data)


def set_reparse_data(path: Path, tag: int, data: bytes) -> None:
    buffer = struct.pack("<LHH", tag, len(data), 0) + data
    set_reparse_point = 0x900A4
    with _windows_handle(path, GENERIC_WRITE, flags=OPEN_REPARSE_POINT) as (kernel32, handle):
        kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
        ]  # fmt: skip
        done = wintypes.DWORD()
        if not kernel32.DeviceIoControl(
            handle, set_reparse_point, buffer, len(buffer), None, 0, ctypes.byref(done), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())


def read_only(path: Path) -> bool:
    return bool(os.lstat(path).st_file_attributes & READ_ONLY)


def set_read_only(path: Path) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel32.SetFileAttributesW(str(path), READ_ONLY):
        raise ctypes.WinError(ctypes.get_last_error())


def older_file_system(monkeypatch):
    """As exFAT and FAT: only the older delete request, which NTFS takes too, and no reparse tags."""
    monkeypatch.setattr("housekeeping.platform._win32.volume", lambda handle: ("exFAT", 0))
    real = _win32._kernel32.GetFileInformationByHandleEx
    attribute_tag_info, invalid_parameter = 9, 87

    def without_tags(handle, kind, *args):
        if kind != attribute_tag_info:
            return real(handle, kind, *args)
        ctypes.set_last_error(invalid_parameter)
        return 0

    monkeypatch.setattr(_win32._kernel32, "GetFileInformationByHandleEx", without_tags)


def older_windows(monkeypatch):
    """As Windows 10 1803: POSIX deletes, and none that passes over the read-only attribute."""
    monkeypatch.setattr(sys, "getwindowsversion", lambda: SimpleNamespace(build=17134))


def watch_read_only(monkeypatch, outside: Path, *, directory: str | None = None) -> list:
    """Collect (name, is read-only) around every delete: of `outside` after it, and of the
    directory of that name before it."""
    seen = []
    real = _win32.delete

    def delete(handle, shown):
        if shown.name == directory:
            seen.append((directory, read_only(shown)))
        try:
            real(handle, shown)
        finally:  # before anything could set the attribute again
            seen.append(("outside", read_only(outside)))

    monkeypatch.setattr(_win32, "delete", delete)
    return seen


@contextmanager
def running(program: Path | str, cwd: Path | str | None = None):
    """Run the program, a copy of cmd.exe, which has answered once this yields.

    Its file is mapped before, but Windows opens its working directory only when it begins to run.
    Its command line does not name it, so the snapshot of used paths does not either.
    """
    pipe, null = subprocess.PIPE, subprocess.DEVNULL
    with subprocess.Popen(
        ["tool"], executable=program, stdin=pipe, stdout=pipe, stderr=null, cwd=cwd
    ) as process:
        process.stdin.write(b"echo ready\r\n")
        process.stdin.flush()
        while (line := process.stdout.readline()).strip() != b"ready":
            assert line, "the program ended"
        try:
            yield
        finally:
            process.communicate()  # closes stdin: cmd.exe ends at the end of its input


@contextmanager
def denied(path: Path, rights: str):
    """Deny the rights on the path to everyone, by an ACL entry. `rights` as icacls spells them.

    An administrator can hold two privileges that open any file. They are off meanwhile.
    """
    everyone = "*S-1-1-0"
    run = lambda *args: subprocess.run(
        ["icacls", str(path), *args], check=True, capture_output=True
    )
    with privileges_off("SeBackupPrivilege", "SeRestorePrivilege"):
        run("/deny", f"{everyone}:({rights})")
        try:
            yield
        finally:
            if os.path.lexists(path):
                run("/remove:d", everyone)


class _Privilege(ctypes.Structure):
    _fields_ = [("count", wintypes.DWORD), ("luid", ctypes.c_byte * 8), ("state", wintypes.DWORD)]


@contextmanager
def privileges_off(*names: str):
    """Switch off those of the privileges that this process holds, until the block ends."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID]
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
        wintypes.LPVOID,
    ]  # fmt: skip
    token = wintypes.HANDLE()
    adjust_and_query = 0x28
    assert advapi32.OpenProcessToken(-1, adjust_and_query, ctypes.byref(token))
    saved = []
    try:
        for name in names:
            wanted, old = _Privilege(count=1, state=0), _Privilege()
            assert advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(wanted.luid))
            size = wintypes.DWORD()
            args = (ctypes.sizeof(old), ctypes.byref(old), ctypes.byref(size))
            assert advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(wanted), *args)
            saved.append(old)  # count is 0 when nothing changed
        yield
    finally:
        for old in saved:
            advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(old), 0, None, None)
        _winapi.CloseHandle(token.value)


WAIT = "import sys; print('ready', flush=True); sys.stdin.read()"


@pytest.fixture
def unit(tmp_path):
    return make_tree(tmp_path / "cache" / "unit")


@pytest.fixture
def base(tmp_path):
    return tmp_path / "trash"


@pytest.fixture(params=["trash", "in place"])
def via(request):
    return request.param


@pytest.fixture
def config(via, base):
    dirs = (base,) if via == "trash" else ()
    return Config(trash_dirs=dirs, log_path=None, log_count=5, log_age=None, log_size=None)


@pytest.fixture
def rest(via, tmp_path, base):
    """The entries of housekeeping that are left, a probe among them."""

    def find():
        own = [*tmp_path.glob("**/.housekeeping-*")]
        return [path for path in own if path != base / ".housekeeping-trash"] + [
            *(base / ".housekeeping-trash").glob("*")
        ]

    return find


@pytest.fixture
def network_drive(free_letter):
    """A drive letter for the C: drive of this machine, over the network."""
    net = lambda *args: subprocess.run(
        ["net", "use", *args], check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    net(free_letter, SHARE, "/persistent:no")
    yield free_letter, SHARE
    net(free_letter, "/delete", "/y")


# Links =====

IS_LINK = {
    "dir": False, "file": False, "dir-link": True, "file-link": True, "junction": True,
    "dangling": True, "dangling-junction": True,
}  # fmt: skip


@pytest.fixture
def links(tmp_path):
    top = tmp_path / "links"
    (top / "dir").mkdir(parents=True)
    (top / "file").write_text("x")
    (top / "dir-link").symlink_to(top / "dir", target_is_directory=True)
    (top / "file-link").symlink_to(top / "file")
    junction(top / "junction", top / "dir")
    (top / "dangling").symlink_to(top / "missing")
    (top / "missing").mkdir()
    junction(top / "dangling-junction", top / "missing")
    (top / "missing").rmdir()
    return top


def test_every_kind_of_link_is_a_link(links):
    lstat = {name: stat.S_ISLNK(platform.lstat(links / name).st_mode) for name in IS_LINK}
    is_link = {name: platform.is_link(links / name) for name in IS_LINK}
    with platform.open_dir(links, grantable=False) as top:
        below = {name: stat.S_ISLNK(top.lstat(name).st_mode) for name in IS_LINK}
    assert lstat == is_link == below == IS_LINK
    assert not platform.is_link(links / "nothing")


def test_scandir_entries_apply_the_same_rule(links):
    with platform.scandir(links) as scan:
        found = {entry.name: entry for entry in scan}
    assert {name: entry.is_symlink() for name, entry in found.items()} == IS_LINK
    modes = {name: e.stat(follow_symlinks=False).st_mode for name, e in found.items()}
    assert {name: stat.S_ISLNK(mode) for name, mode in modes.items()} == IS_LINK
    dirs = {name for name, entry in found.items() if entry.is_dir(follow_symlinks=False)}
    files = {name for name, entry in found.items() if entry.is_file(follow_symlinks=False)}
    assert dirs == {"dir"} and files == {"file"}
    assert {name for name, e in found.items() if e.is_dir()} == {"dir", "dir-link", "junction"}
    assert all(entry.path == str(links / name) for name, entry in found.items())


def test_lstat_keeps_the_other_fields(links):
    ours, plain = platform.lstat(links / "junction"), os.lstat(links / "junction")
    assert (ours.st_ino, ours.st_dev, ours.st_mtime_ns) == (
        plain.st_ino, plain.st_dev, plain.st_mtime_ns,
    )  # fmt: skip
    assert ours.st_reparse_tag == plain.st_reparse_tag


def test_junction_below_root_is_not_entered(tmp_path):
    outside = make_tree(tmp_path / "outside")
    root = tmp_path / "root"
    (root / "real" / "unit").mkdir(parents=True)
    junction(root / "junction", outside)
    assert units.at_depth(root, 2) == [root / "real" / "unit"]
    assert look(root, now=time.time() + 60, reset=True).size == 0


@pytest.mark.parametrize("name", ["a?b", "a|b", "x" * 300, "missing"])
def test_lstat_of_an_invalid_name_is_not_found(tmp_path, name):
    with pytest.raises(FileNotFoundError) as raised:
        platform.lstat(tmp_path / name)
    assert raised.value.filename == str(tmp_path / name)


def test_errors_name_the_path_that_the_caller_gave(tmp_path):
    (tmp_path / "file").write_text("x")
    for path in (tmp_path / "missing", tmp_path / "file"):
        with pytest.raises(OSError) as raised, platform.scandir(path) as scan:
            list(scan)
        assert raised.value.filename == str(path)


# Deleting =====


def test_junction_in_trash_entry_is_removed_as_link(tmp_path, unit, config, rest):
    outside = make_tree(tmp_path / "outside")
    junction(unit / "junction", outside)
    (unit / "link").symlink_to(outside, target_is_directory=True)
    junction(unit / "a" / "loop", unit)
    assert remove(unit, config).removed == (0,)
    assert is_whole(outside) and not unit.exists() and rest() == []


def test_a_junction_unit_is_removed_as_link(tmp_path, config, rest):
    outside = make_tree(tmp_path / "outside")
    link = junction(tmp_path / "junction", outside)
    assert remove(link, config).removed == (0,)
    assert is_whole(outside) and not os.path.lexists(link) and rest() == []


def test_a_volume_mounted_in_the_unit_is_removed_as_link(unit, config, rest):
    """Only an administrator can mount one. This is the same reparse point, for a volume that is not
    connected: a walk that follows it fails, and can delete nothing."""
    mounted = unit / "a" / "volume"
    mounted.mkdir()
    make_junction_of(mounted, "Volume{00000000-0000-0000-0000-000000000000}\\")
    assert platform.is_link(mounted)
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and rest() == []


def test_read_only_git_object_is_deleted(unit, config, rest):
    set_read_only(unit / "a" / "b" / "file")
    set_read_only(unit / "a")
    set_read_only(unit)
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and rest() == []


def test_read_only_outside_the_unit_never_changes(tmp_path, unit, config, rest):
    """A link has its own attribute. A hard link shares it with the file outside."""
    outside = make_tree(tmp_path / "outside")
    for path in (outside / "top", outside / "a"):
        set_read_only(path)
    (unit / "file-link").symlink_to(outside / "top")
    (unit / "dir-link").symlink_to(outside / "a", target_is_directory=True)
    junction(unit / "junction", outside / "a")
    os.link(outside / "top", unit / "hard-link")
    for name in ("file-link", "dir-link", "junction"):
        set_read_only(unit / name)
        assert read_only(unit / name)
    assert remove(unit, config).removed == (0,)
    assert rest() == [] and is_whole(outside)
    assert read_only(outside / "top") and read_only(outside / "a")


def test_a_read_only_entry_keeps_its_attribute_while_it_is_deleted(
    tmp_path, unit, config, rest, monkeypatch
):
    """Every hard link of a file shares the attribute, so a kill after a change would leave the
    one outside writable."""
    outside = tmp_path / "outside"
    outside.write_text("x")
    os.link(outside, unit / "a" / "hard-link")
    set_read_only(outside)
    set_read_only(unit / "a")
    seen = watch_read_only(monkeypatch, outside, directory="a")
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and rest() == []
    assert set(seen) == {("outside", True), ("a", True)}


def test_a_read_only_entry_whose_attribute_cannot_be_written_goes_or_is_reported(
    tmp_path, unit, config, rest
):
    """Newer updates of Windows refuse the delete: 26100.34034 does, 26100.10253 does not."""
    outside = tmp_path / "outside"
    outside.write_text("x")
    os.link(outside, unit / "a" / "hard-link")
    set_read_only(outside)
    set_read_only(unit / "a")
    with denied(outside, "WA"), denied(unit / "a", "WA"):
        try:
            assert remove(unit, config).removed == (0,)
        except Leftover as leftover:
            assert "hard-link" in str(leftover) and rest() != []
        else:
            assert rest() == []
        assert not unit.exists() and read_only(outside)


# The two ways to delete a read-only entry: past the attribute, and by clearing it.
EVERY_WAY = pytest.mark.parametrize("lacking", [None, older_file_system, older_windows])


@EVERY_WAY
@pytest.mark.parametrize("attribute", [False, True])
def test_a_program_that_is_running_is_in_use_and_keeps_its_attribute(
    unit, monkeypatch, lacking, attribute
):
    """Windows refuses to delete it, with the same error as for the attribute."""
    if lacking:
        lacking(monkeypatch)
    program = unit / "program.exe"
    shutil.copyfile(os.environ["COMSPEC"], program)
    if attribute:
        set_read_only(program)
    with platform.open_dir(unit, grantable=True) as top:
        with running(program):
            with pytest.raises(InUse) as raised:
                top.unlink("program.exe")
            assert raised.value.filename == str(program)
            assert read_only(program) == attribute
        top.unlink("program.exe")
        assert not program.exists()


def deny_delete(handle, shown):
    raise _win32.error(5, shown)


@EVERY_WAY
def test_a_refused_delete_of_a_file_that_nobody_uses_is_a_permission_error(
    unit, monkeypatch, lacking
):
    if lacking:
        lacking(monkeypatch)
    set_read_only(unit / "top")
    monkeypatch.setattr(_win32, "delete", deny_delete)
    with platform.open_dir(unit, grantable=True) as top, pytest.raises(PermissionError):
        top.unlink("top")
    assert read_only(unit / "top")


def no_answer(*args):
    """As NtQueryInformationFile for a file system that does not know the question."""
    invalid_device_request = 0xC0000010
    return invalid_device_request


def test_a_refused_delete_is_a_permission_error_when_windows_cannot_say_who_uses_the_file(
    unit, monkeypatch
):
    monkeypatch.setattr(_win32, "_NtQueryInformationFile", no_answer)
    monkeypatch.setattr(_win32, "delete", deny_delete)
    with platform.open_dir(unit, grantable=True) as top, pytest.raises(PermissionError):
        top.unlink("top")


def test_a_moved_unit_with_a_loaded_dll_waits_for_a_purge_after_its_process(unit, config, rest):
    """A DLL, because cmd.exe opens its own program now and then, and the move refuses that."""
    with loading(dll_in(unit / "sub")):
        assert remove(unit, config).removed == (0,)
        assert not unit.exists()
        assert purge(config) == [] and len(rest()) == 1
    assert purge(config) == [] and rest() == []


@pytest.mark.parametrize("lacking", [older_file_system, older_windows])
def test_a_read_only_attribute_that_cannot_be_cleared_is_reported(
    unit, config, rest, monkeypatch, lacking
):
    lacking(monkeypatch)
    file = unit / "a" / "b" / "file"
    set_read_only(file)
    with denied(file, "WA"):
        with pytest.raises(Leftover) as raised:
            remove(unit, config)
        assert "file" in str(raised.value) and raised.value.errno == errno.EACCES
        [entry] = rest()
        file = entry / "a" / "b" / "file"
        assert read_only(file)
        subprocess.run(["icacls", file, "/remove:d", "*S-1-1-0"], check=True, capture_output=True)
    assert purge(config) == [] and rest() == []


def test_deep_unit_beyond_max_path_is_deleted(tmp_path, config, rest):
    unit = tmp_path.joinpath("cache", *["d" * 100] * 3, "unit")
    assert len(str(unit)) > 300
    make_tree(long_path(unit))
    assert look(unit, now=time.time() + 60, reset=False).size == 2
    assert remove(unit, config).removed == (0,)
    assert not long_path(unit).exists() and long_path(unit.parent).exists()
    assert [*long_path(unit.parent).iterdir()] == [] and rest() == []


def test_a_leftover_beyond_max_path_is_purged(tmp_path, config, monkeypatch, via, base):
    unit = tmp_path.joinpath("cache", *["d" * 100] * 3, "unit")
    make_tree(long_path(unit))
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        remove(unit, config)
    parent = base / ".housekeeping-trash" if via == "trash" else long_path(unit.parent)
    assert len([*parent.iterdir()]) == 1
    assert purge(config) == []
    assert [*parent.iterdir()] == []


@pytest.mark.parametrize("name", ["moved", "claimed"])
def test_an_entry_whose_path_became_too_long_is_reported_and_stays(
    tmp_path, unit, config, monkeypatch, via, base, rest, name
):
    """The move makes each path below the unit longer. Windows looks up none of 32,767 units."""
    trash_name = base / ".housekeeping-trash" / HEX16
    entry = trash_name if via == "trash" else unit.with_name(f".housekeeping-trash-{HEX16}")
    if name == "claimed":
        entry = entry.with_name(entry.name + names.CLAIMED_SUFFIX)
    length = 32767 - len(str(entry)) + len(str(unit))
    directory = long_path(unit) / "deep"
    while length - len(str(directory)) > 230:
        directory /= "d" * 200
    directory.mkdir(parents=True)
    file = directory / ("f" * (length - len(str(directory)) - 1))
    file.write_text("x")
    if name == "moved":
        with pytest.raises(Leftover):
            remove(unit, config)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
            remove(unit, config)
    assert [len(purge(config)) for _ in range(2)] == [1, 1]
    [entry] = rest()
    back = long_path(tmp_path / "deep")  # short enough to look at the file, and to delete it
    os.rename(long_path(entry) / "deep", back)
    assert (back / file.relative_to(long_path(unit) / "deep")).read_text() == "x"
    shutil.rmtree(back)
    assert purge(config) == [] and rest() == []


def test_a_listed_entry_that_cannot_be_looked_up_is_reported(
    unit, config, monkeypatch, rest, tmp_path
):
    """As a name with a colon that another system left on FAT. NTFS takes no such name."""
    kind = dir_type(tmp_path)
    real = kind.lstat

    def lstat(self, name):
        if name == "file":
            raise _win32.error(_win32.INVALID_NAME, self.path / name)
        return real(self, name)

    with monkeypatch.context() as patch:
        patch.setattr(kind, "lstat", lstat)
        with pytest.raises(Leftover):
            remove(unit, config)
        assert [len(purge(config)) for _ in range(2)] == [1, 1]
    [entry] = rest()
    assert (entry / "a" / "b" / "file").read_text() == "x"
    assert purge(config) == [] and rest() == []


def test_the_time_of_a_unit_whose_path_is_too_long_to_look_up_is_kept(tmp_path):
    """That error says nothing about the path, as on POSIX."""
    start = f"{long_path(tmp_path)}\\"
    count, left = divmod(32767 - len(start) - 1, 201)
    unit = start + f"{'d' * 200}\\" * count + "x" * (left + 1)
    state = State(tmp_path / "state.json")
    state.record(unit, 5.0)
    state.save()
    State.load(state.path).save()
    assert State.load(state.path).last_used(unit) == 5.0


@pytest.mark.parametrize("lacking", [older_file_system, older_windows])
def test_read_only_entries_are_deleted_by_clearing_the_attribute(
    tmp_path, unit, config, rest, monkeypatch, lacking
):
    outside = tmp_path / "outside"
    outside.write_text("x")
    set_read_only(outside)
    os.link(outside, unit / "a" / "hard-link")
    set_read_only(unit / "a")
    lacking(monkeypatch)
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and rest() == [] and read_only(outside)


@pytest.mark.parametrize("name", ["unit.", "unit ", "nul", "con.txt", "unit. ."])
def test_a_name_that_win32_would_change_is_deleted_and_its_lookalike_stays(
    tmp_path, config, name, rest
):
    cache = tmp_path / "cache"
    lookalike = make_tree(cache / "unit")
    os.mkdir(literal(cache, name))
    Path(literal(cache, name, "file")).write_text("x")
    [unit] = [path for path in units.children(cache) if path.name == name]
    assert look(unit, now=time.time() + 60, reset=False).size == 1
    assert remove(unit, config).removed == (0,)
    assert os.listdir(cache) == ["unit"] and is_whole(lookalike) and rest() == []


def test_a_parent_that_win32_would_change_does_not_lead_to_its_lookalike(
    tmp_path, config, monkeypatch, rest
):
    lookalike = make_tree(tmp_path / "v1" / "unit")
    os.makedirs(literal(tmp_path, "v1.", "unit"))
    unit = tmp_path / "v1." / "unit"
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        assert remove(unit, config).removed == (0,)
    assert is_whole(lookalike)
    assert "unit" not in os.listdir(literal(tmp_path, "v1."))
    assert purge(config) == []
    assert os.listdir(literal(tmp_path, "v1.")) == [] and is_whole(lookalike)


# A character above U+FFFF, which Windows counts as two.
SMILE = "\U0001f600"


@pytest.mark.parametrize(
    ("directory", "name", "neighbour"),
    [(SMILE, "v10", "v1"), (SMILE, "a", "keep"), (f"{SMILE * 2}x", "a", "keep")],
    ids=["shorter name", "one emoji", "two emoji"],
)
def test_a_unit_below_an_emoji_is_deleted_and_nothing_else(
    tmp_path, config, rest, directory, name, neighbour
):
    cache = tmp_path / "cache"
    kept, unit = make_tree(cache / directory / neighbour), make_tree(cache / directory / name)
    assert remove(unit, config).removed == (0,)
    assert os.listdir(cache) == [directory] and os.listdir(cache / directory) == [neighbour]
    assert is_whole(kept) and rest() == []


@pytest.mark.parametrize("step", ["unlink", "rmdir", "open"])
def test_an_entry_with_an_emoji_is_not_its_shorter_neighbour(tmp_path, step):
    parent, name, neighbour = tmp_path / "top", f"{SMILE}ab", f"{SMILE}a"
    parent.mkdir()
    for path in (parent / name, parent / neighbour):
        path.write_text("x") if step == "unlink" else path.mkdir()
    with platform.open_dir(parent, grantable=True) as top:
        if step == "open":
            with top.open(name, top.lstat(name)) as child:
                assert child.stat().st_ino == os.lstat(parent / name).st_ino
        else:
            getattr(top, step)(name)
            assert top.names() == [neighbour]


def test_a_unit_that_holds_emoji_names_is_deleted(unit, config, rest):
    """Two of them hold half of a pair, which Windows allows."""
    for name in (f"{SMILE}.txt", f"{SMILE}\ud83d", f"{SMILE}\ud83d1"):
        (unit / "a" / name).write_text("x")
    make_tree(unit / (SMILE * 2))
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and rest() == []


def test_a_trash_directory_below_an_emoji_is_used(tmp_path, unit, monkeypatch, capsys):
    base = tmp_path / SMILE / "trash"
    config = Config((base,), log_path=None, log_count=5, log_age=None, log_size=None)
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        assert remove(unit, config).removed == (0,)
    assert "skipped trash dir" not in capsys.readouterr().err
    [entry] = (base / ".housekeeping-trash").iterdir()
    assert is_whole(entry) and not unit.exists()
    assert purge(config) == [] and os.listdir(entry.parent) == []


def test_a_unit_in_another_case_is_that_unit(unit, config, rest):
    assert remove(unit.parent / "UNIT", config).removed == (0,)
    assert not unit.exists() and rest() == []
    with pytest.raises(Vanished):
        remove(unit.parent / "UNIT", config)


def test_an_unlistable_subdirectory_is_reported_and_stays(unit, config, rest):
    with denied(unit / "a", "RD"):
        size = look(unit, now=time.time() + 60, reset=False).size
        with pytest.raises(Leftover):
            remove(unit, config)
        assert size == 1
        [entry] = rest()
        subprocess.run(["icacls", entry / "a", "/remove:d", "*S-1-1-0"], check=True, capture_output=True)  # fmt: skip
        assert (entry / "a" / "b" / "file").exists()
    assert purge(config) == [] and rest() == []


# In use =====


@pytest.mark.parametrize("below", ["", "a", "a/b"])
def test_cwd_in_unit_keeps_it_in_use(unit, config, below, rest):
    with child(WAIT, cwd=unit / below):
        with pytest.raises(InUse):
            remove(unit, config)
        assert is_whole(unit) and rest() == []
    assert remove(unit, config).removed == (0,)


def test_open_file_below_unit_keeps_it_in_use(unit, config, rest):
    with _windows_handle(unit / "a" / "b" / "file", READ):  # shares all, also the delete
        with pytest.raises(InUse):
            remove(unit, config)
        assert is_whole(unit) and rest() == []
    assert remove(unit, config).removed == (0,)


@pytest.mark.parametrize("name", ["", "a", "a/b"])
def test_a_directory_handle_keeps_the_unit_in_use(unit, config, name, rest):
    with _windows_handle(unit / name, LIST_DIRECTORY):
        with pytest.raises(InUse):
            remove(unit, config)
        assert is_whole(unit) and rest() == []


def test_an_open_file_unit_is_in_use(tmp_path, config, rest):
    file = tmp_path / "file"
    file.write_text("x")
    with _windows_handle(file, READ):
        with pytest.raises(InUse):
            remove(file, config)
        assert file.read_text() == "x" and rest() == []
    assert remove(file, config).removed == (0,)


def test_an_open_file_in_a_later_member_rolls_the_group_back(tmp_path, config, rest):
    members = [make_tree(tmp_path / name / "unit") for name in ("1", "2")]
    file = tmp_path / "3" / "unit"
    file.parent.mkdir()
    file.write_text("x")
    group = Group((members[0], file, members[1]))
    with _windows_handle(members[1] / "a" / "b" / "file", READ), pytest.raises(InUse):
        remove(group, config)
    assert all(is_whole(member) for member in members) and file.read_text() == "x"
    assert rest() == []


# Moves =====


@pytest.mark.parametrize("kind", ["directory", "file"])
@pytest.mark.parametrize("held", [False, True])
def test_move_denied_by_acl_is_permission_error(tmp_path, unit, kind, held):
    """Error 5 says "in use" only where the target takes entries, or a unit would stay for good."""
    target = tmp_path / "target"
    target.mkdir()
    source = unit if kind == "directory" else unit / "top"
    opened = unit / "a" / "b" / "file" if held else tmp_path
    with denied(target, "WD,AD"), _windows_handle(opened, READ):
        assert not platform.writable(target)
        with pytest.raises(PermissionError):
            platform.move(source, target / "new")
    assert is_whole(unit) and os.listdir(target) == []


def test_a_source_that_may_not_be_deleted_is_a_permission_error(tmp_path, unit):
    with denied(unit.parent, "DC"), denied(unit, "DE"), pytest.raises(PermissionError):
        platform.move(unit, tmp_path / "new")
    assert is_whole(unit)


def test_an_unwritable_trash_directory_is_skipped(tmp_path, unit, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    (first / ".housekeeping-trash").mkdir(parents=True)
    config = Config((first, second), log_path=None, log_count=5, log_age=None, log_size=None)
    with denied(first / ".housekeeping-trash", "WD,AD"):
        assert remove(unit, config).removed == (0,)
    assert not unit.exists() and (second / ".housekeeping-trash").exists()
    assert "skipped trash dir" in capsys.readouterr().err


@pytest.mark.parametrize("root", ["{drive}", "\\\\?\\{drive}", "\\\\127.0.0.1\\claude-no-share\\"])
def test_a_trash_directory_whose_root_is_missing_is_skipped(
    tmp_path, unit, monkeypatch, capsys, root
):
    """The parent of a root is the root itself, so a second look at a path would never end."""
    free = next(f"{x}:\\" for x in "ZYXWVUTSRQONMLKJIHGFED" if f"{x}:\\" not in os.listdrives())
    first, second = Path(root.format(drive=free)) / "caches" / "trash", tmp_path / "second"
    real, seen = os.path.lexists, set()

    def lexists(path):
        assert path not in seen
        seen.add(path)
        return real(path)

    monkeypatch.setattr(os.path, "lexists", lexists)
    config = Config((first, second), log_path=None, log_count=5, log_age=None, log_size=None)
    assert remove(unit, config).removed == (0,)
    assert not unit.exists() and (second / ".housekeeping-trash").is_dir()
    assert f"skipped trash dir {first}: " in capsys.readouterr().err
    assert purge(config) == []


def test_the_probe_of_a_directory_leaves_nothing(tmp_path):
    assert platform.writable(tmp_path / "home")
    assert os.listdir(tmp_path / "home") == []


@pytest.mark.parametrize("move", ["move", "move_back"])
@pytest.mark.parametrize("source", ["directory", "file", "junction"])
@pytest.mark.parametrize("target", ["empty directory", "file", "junction", "dangling symlink"])
def test_a_move_never_replaces_anything(tmp_path, unit, move, source, target):
    outside = make_tree(tmp_path / "outside")
    new = tmp_path / "new"
    if target == "empty directory":
        new.mkdir()
    elif target == "file":
        new.write_text("new")
    elif target == "junction":
        junction(new, outside)
    else:
        new.symlink_to(tmp_path / "missing")
    moved = {"directory": unit, "file": unit / "top"}.get(source) or junction(tmp_path / "j", unit)
    kept = os.lstat(new).st_ino
    with pytest.raises(FileExistsError):
        getattr(platform, move)(moved, new)
    assert os.lstat(new).st_ino == kept and is_whole(unit) and is_whole(outside)


@pytest.mark.parametrize("move", ["move", "move_back"])
@pytest.mark.parametrize("neighbour", [f"{SMILE}v1", "other"], ids=["shorter name", "other"])
def test_a_move_to_a_name_with_an_emoji_gives_that_name(tmp_path, unit, move, neighbour):
    target, name = tmp_path / "target", f"{SMILE}v10"
    kept = make_tree(target / neighbour)
    getattr(platform, move)(unit, target / name)
    assert set(os.listdir(target)) == {neighbour, name}
    assert is_whole(kept) and is_whole(target / name) and not unit.exists()


@pytest.mark.parametrize(
    ("length", "too_long"),
    [
        (32766, set()),
        (32767, {"lstat", "move to"}),  # Windows itself says so, and Python makes it ENOENT
        (32768, {"lstat", "unlink", "move", "move to"}),
    ],
)
def test_a_path_is_too_long_by_the_length_that_windows_counts(tmp_path, unit, length, too_long):
    """The field for the length would wrap, so a longer path would name another one."""

    def missing(start: str = "") -> str:
        """Names that make `start` as long as `length`."""
        units = lambda text: len(text.encode("utf-16-le")) // 2
        count, rest = divmod(length - units(start) - 1, 201)
        names = f"{SMILE * 100}\\" * count + "x" * (rest + 1)
        assert units(start + names) == length and len(start + names) < 32766
        return names

    prefix = f"{long_path(unit)}\\"
    with platform.open_dir(unit, grantable=False) as top:
        steps = {
            "lstat": lambda: top.lstat(missing(prefix)),
            "unlink": lambda: top.unlink(missing()),
            "move": lambda: platform.move(unit / missing(prefix), tmp_path / "new"),
            "move to": lambda: platform.move(unit / "top", unit / missing(prefix)),
        }
        for step, refused in steps.items():
            with pytest.raises(OSError) as raised:
                refused()
            assert raised.value.errno == (errno.ENAMETOOLONG if step in too_long else errno.ENOENT)
    assert is_whole(unit)


def test_a_move_takes_the_link_and_not_its_target(tmp_path, unit):
    link = junction(tmp_path / "junction", unit)
    platform.move(link, tmp_path / "moved")
    assert is_whole(unit) and os.readlink(tmp_path / "moved") == f"\\\\?\\{unit}"
    assert not os.path.lexists(link)


# Open directories =====


def swap_for_directory(victim: Path, outside: Path) -> None:
    victim.rename(victim.with_name("moved"))
    shutil.copytree(outside, victim)


def swap_for_junction(victim: Path, outside: Path) -> None:
    victim.rename(victim.with_name("moved"))
    junction(victim, outside)


def swap_for_file(victim: Path, outside: Path) -> None:
    victim.rename(victim.with_name("moved"))
    victim.write_text("x")


def swap_in_place(victim: Path, outside: Path) -> None:
    shutil.rmtree(victim / "a")
    (victim / "top").unlink()
    make_junction_of(victim, outside)


@pytest.mark.parametrize(
    "swap", [swap_for_directory, swap_for_junction, swap_for_file, swap_in_place]
)
@pytest.mark.parametrize("by", ["name", "path"])
def test_open_returns_none_for_swapped_dir(tmp_path, unit, swap, by):
    outside = make_tree(tmp_path / "outside")
    with platform.open_dir(unit.parent, grantable=False) as parent:
        seen = parent.lstat("unit")
        swap(unit, outside)
        count = handles()
        if by == "name":
            assert parent.open("unit", seen) is None
        else:
            assert platform.open_dir(unit, grantable=False, seen=seen) is None
        assert handles() == count
    assert is_whole(outside)


def test_open_of_a_vanished_dir_is_not_found(unit):
    with platform.open_dir(unit, grantable=False) as top:
        seen = top.lstat("a")
        shutil.rmtree(unit / "a")
        with pytest.raises(FileNotFoundError):
            top.open("a", seen)


def test_open_dir_of_a_file_is_an_error(unit):
    with pytest.raises(NotADirectoryError):
        platform.open_dir(unit / "top", grantable=False)


def test_an_open_directory_and_those_above_it_stay_where_they_are(tmp_path, unit):
    with platform.open_dir(unit / "a", grantable=False):
        for path in (unit / "a", unit, unit.parent):
            with pytest.raises(PermissionError):
                os.rename(path, tmp_path / "new")
        shutil.rmtree(unit / "a" / "b")
        with pytest.raises(PermissionError):
            os.rmdir(unit / "a")


def test_an_open_directory_that_becomes_a_junction_leads_nowhere(tmp_path, unit):
    """Windows allows that change while the directory is open and empty."""
    outside = make_tree(tmp_path / "outside")
    with platform.open_dir(unit / "a", grantable=True) as top:
        shutil.rmtree(unit / "a" / "b")
        make_junction_of(unit / "a", outside)
        seen = platform.lstat(outside / "a")
        with pytest.raises(OSError):
            top.open("a", seen)
        with pytest.raises(OSError):
            top.unlink("top")
        shutil.rmtree(outside / "a" / "b")
        with pytest.raises(OSError):
            top.rmdir("a")
    assert (outside / "top").read_text() == "y" and (outside / "a").is_dir()


@pytest.mark.parametrize("step", ["lstat", "open", "names", "unlink", "rmdir"])
@pytest.mark.parametrize("name", ["a", "b"])
def test_a_junction_swapped_in_at_any_step_of_a_delete_never_leads_outside(
    tmp_path, unit, config, monkeypatch, step, name
):
    """At `unlink`, the delete has the directory and those above it open, so Windows refuses."""
    outside = make_tree(tmp_path / "outside")
    outcome = []

    def swap():
        [entry] = [top.parent for top in tmp_path.glob("**/top") if top.parent != outside]
        victim = entry / "a" if name == "a" else entry / "a" / "b"
        try:
            victim.rename(victim.with_name("moved"))
        except PermissionError:
            outcome.append("refused")
        else:
            junction(victim, outside)
            outcome.append("swapped")

    # The unit's file `top` stays until the end of the walk, so the hook finds the entry by it.
    monkeypatch.setattr(dir_type(tmp_path), "names", sorted_names(dir_type(tmp_path).names))
    accept = lambda self, *args: step == "names" or args[0] in (name, "file")
    before(monkeypatch, dir_type(tmp_path), step, swap, when=accept)
    with suppress(Leftover):
        remove(unit, config)
    assert outcome == ["refused" if step == "unlink" else "swapped"]
    assert is_whole(outside)


def sorted_names(real):
    return lambda self: sorted(real(self), reverse=True)  # the walk takes the last name first


def test_unlink_and_rmdir_remove_only_their_own_kind(tmp_path, unit):
    (unit / "empty").mkdir()
    junction(unit / "junction", tmp_path)
    with platform.open_dir(unit, grantable=True) as top:
        with pytest.raises(OSError):
            top.unlink("empty")
        for name in ("top", "junction"):
            with pytest.raises(OSError):
                top.rmdir(name)
        with pytest.raises(OSError) as raised:
            top.rmdir("a")
        assert raised.value.errno == errno.ENOTEMPTY
        for name in ("missing", "a?b"):
            with pytest.raises(FileNotFoundError):
                top.unlink(name)
        assert sorted(top.names()) == ["a", "empty", "junction", "top"]


def test_an_entry_that_a_process_keeps_to_itself_is_in_use(unit):
    with platform.open_dir(unit, grantable=True) as top:
        seen = top.lstat("a")
        with unlistable(unit / "a"), unlistable(unit / "top"):
            for refused in (
                lambda: top.open("a", seen),
                lambda: top.rmdir("a"),
                lambda: top.unlink("top"),
                lambda: platform.open_dir(unit / "a", grantable=False),
            ):
                with pytest.raises(InUse):
                    refused()
    assert is_whole(unit)


@contextmanager
def being_deleted(path: Path):
    delete = 0x10000
    with _windows_handle(path, delete) as (kernel32, handle):
        kernel32.SetFileInformationByHandle.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]  # fmt: skip
        assert kernel32.SetFileInformationByHandle(handle, 4, ctypes.byref(ctypes.c_ubyte(1)), 1)
        yield


@pytest.mark.parametrize("name", ["top", "empty"])
def test_an_entry_that_another_process_is_deleting_is_in_use(unit, name):
    """Its name stays until the last handle closes. Windows says "access denied" meanwhile."""
    (unit / "empty").mkdir()
    with platform.open_dir(unit, grantable=True) as top:
        seen = top.lstat(name)
    with platform.open_dir(unit, grantable=True) as top, being_deleted(unit / name):
        for refused in (
            lambda: top.lstat(name),
            lambda: top.open(name, seen),
            lambda: top.unlink(name),
            lambda: top.rmdir(name),
        ):
            with pytest.raises(InUse):
                refused()
        assert look(unit, now=time.time() + 60, reset=True).size == (1 if name == "top" else 2)
    assert not os.path.lexists(unit / name)


@pytest.mark.parametrize("name", ["file", "empty"])
def test_a_directory_whose_entries_are_all_being_deleted_is_in_use(unit, monkeypatch, name):
    """Without POSIX deletes, a deleted name stays until the last handle on it closes."""
    older_file_system(monkeypatch)
    (unit / "a" / "b" / "empty").mkdir()
    with platform.open_dir(unit / "a", grantable=True) as top:
        with _windows_handle(unit / "a" / "b" / name, LIST_DIRECTORY):
            with platform.open_dir(unit / "a" / "b", grantable=True) as below:
                below.unlink(name) if name == "file" else below.rmdir(name)
                [other] = {"file", "empty"} - {name}
            with pytest.raises(OSError) as raised:
                top.rmdir("b")
            assert raised.value.errno == errno.ENOTEMPTY and not isinstance(raised.value, InUse)
            with platform.open_dir(unit / "a" / "b", grantable=True) as below:
                below.unlink(other) if other == "file" else below.rmdir(other)
            with pytest.raises(InUse):
                top.rmdir("b")
        top.rmdir("b")
        assert top.names() == []


@pytest.mark.parametrize("held", ["a/b/file", "a/b", "a"])
def test_a_purge_skips_a_claimed_entry_that_another_process_has_open(
    unit, config, monkeypatch, rest, held
):
    older_file_system(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        remove(unit, config)
        assert purge(config) == []  # claims it
    [entry] = rest()
    with _windows_handle(entry / held, READ):
        assert purge(config) == []
        assert purge(config) == []
        assert rest() == [entry]
    assert purge(config) == [] and rest() == []


def test_an_open_directory_has_the_times_that_lstat_gives(unit):
    """os.fstat takes the last change for st_ctime, so a rename would count as a use."""
    os.utime(unit, (1_000_000, 1_000_000))
    with platform.open_dir(unit, grantable=False) as top:
        found, expected = top.stat(), platform.lstat(unit)
    for field in ("st_ctime", "st_ctime_ns", "st_mtime_ns", "st_ino", "st_dev", "st_mode"):
        assert getattr(found, field) == getattr(expected, field)
    assert found[stat.ST_CTIME] == expected[stat.ST_CTIME]


# Handles =====


def test_no_handle_stays_open(tmp_path, unit, config, monkeypatch):
    remove(make_tree(tmp_path / "warm-up" / "unit"), config)
    look(unit, now=time.time() + 60, reset=True)
    count = handles()
    look(unit, now=time.time() + 60, reset=True)
    with unlistable(unit / "a" / "b"):
        look(unit, now=time.time() + 60, reset=True)
        with pytest.raises(InUse):
            remove(unit, config)
    assert handles() == count

    def fail(self):
        raise OSError(errno.EIO, "no stat")

    with monkeypatch.context() as patch:
        patch.setattr(dir_type(tmp_path), "stat", fail)
        with pytest.raises(OSError, match="no stat"):
            look(unit, now=time.time() + 60, reset=True)
        with pytest.raises(OSError, match="no stat"):
            trash._delete(unit, grantable=False)
    with monkeypatch.context() as patch:  # the driver's own look at what it opened
        patch.setattr(os, "fstat", lambda fd: fail(fd))
        for seen in (None, os.lstat(unit)):
            with pytest.raises(OSError, match="no stat"):
                platform.open_dir(unit, grantable=False, seen=seen)
    assert handles() == count
    remove(unit, config)
    assert purge(config) == []
    assert handles() == count


def test_a_deep_walk_holds_few_handles(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    bottom = long_path(unit).joinpath(*["d"] * 200)
    bottom.mkdir(parents=True)
    (bottom / "f").write_text("xyz")
    look(unit, now=time.time() + 60, reset=False)
    count, most = handles(), []
    kind = dir_type(tmp_path)
    real = kind.names
    monkeypatch.setattr(kind, "names", lambda self: most.append(handles()) or real(self))
    assert look(unit, now=time.time() + 60, reset=False).size == 3
    assert len(most) == 201 and max(n.total() for n in most) <= count.total() + 5
    assert handles() == count


# Two purges =====

PURGE_THAT_STOPS = """
import sys
from pathlib import Path
from housekeeping import platform
from housekeeping.config import Config
from housekeeping.trash import purge
step, name, home, dirs = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
with platform.open_dir(home, grantable=False) as probe:
    kind = type(probe)
real, stopped = getattr(kind, step), []
def hooked(self, *args):
    if not stopped and (not args or args[0].startswith(name)):
        stopped.append(True)
        print("ready", flush=True)
        sys.stdin.readline()
    return real(self, *args)
setattr(kind, step, hooked)
config = Config(tuple(map(Path, dirs)), log_path=None, log_count=5, log_age=None, log_size=None)
print(purge(config), flush=True)
"""


@pytest.mark.parametrize(
    ("step", "name"),
    [("open", ""), ("names", ""), ("unlink", ""), ("rmdir", "b"), ("rmdir", "a"), ("rmdir", "")],
)
def test_two_purges_of_one_entry_cause_no_error(
    unit, config, monkeypatch, isolated_env, rest, step, name
):
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        remove(unit, config)
    args = (step, name, isolated_env, *config.trash_dirs)
    with child(PURGE_THAT_STOPS, *args) as other:
        assert purge(config) == []
        other.stdin.write("go on\n")
        other.stdin.flush()
        assert other.stdout.readline() == "[]\n"
    assert purge(config) == [] and rest() == []


# Volumes and paths =====


QUERIES = ["GetFileInformationByHandleEx", "GetVolumeInformationByHandleW"]


@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("code", [2, 3, 123])
@pytest.mark.parametrize("kind", ["file", "directory"])
def test_a_failed_query_of_an_open_entry_never_means_that_it_is_gone(
    unit, config, rest, monkeypatch, query, code, kind
):
    def fail(*args):
        ctypes.set_last_error(code)
        return 0

    with monkeypatch.context() as patch:
        patch.setattr(_win32._kernel32, query, fail)
        with pytest.raises(Leftover):
            remove(unit / "top" if kind == "file" else unit, config)
        assert [len(purge(config)) for _ in range(2)] == [1, 1]
    assert len(rest()) == 1
    assert purge(config) == [] and rest() == []


def test_a_directory_without_a_drive_letter_is_named_with_the_cause(unit, base, monkeypatch):
    def fail(*args):
        ctypes.set_last_error(3)
        return 0

    config = Config((base,), log_path=None, log_count=5, log_age=None, log_size=None)
    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", lambda *args, **kwargs: None)
        remove(unit, config)
    with monkeypatch.context() as patch:
        patch.setattr(_win32._kernel32, "GetFinalPathNameByHandleW", fail)
        [message] = purge(config)
    assert str(base / ".housekeeping-trash") in message.replace("\\\\", "\\")
    assert "drive letter" in message


def test_canonical_is_the_plain_path_in_the_case_on_disk(tmp_path):
    target = make_tree(tmp_path / "Target")
    junction(tmp_path / "Junction", target)
    (tmp_path / "Link").symlink_to(target, target_is_directory=True)
    canonical = lambda *names: platform.canonical(str(tmp_path.joinpath(*names)))
    assert canonical("target", "A") == str(target / "a")
    assert canonical("junction", "A") == canonical("link", "A") == str(target / "a")
    assert canonical("junction") == str(tmp_path / "Junction")
    assert canonical("link") == str(tmp_path / "Link")
    assert canonical("junction", "Missing", "x") == str(target / "Missing" / "x")
    assert platform.canonical(f"\\\\?\\{target}") == str(target)


@contextmanager
def unopenable(file: Path):
    """Nobody can open the file, not even for its attributes: those come with the right to list."""
    with denied(file, "RA"), denied(file.parent, "RD"):
        yield


def test_canonical_of_what_cannot_be_opened_is_an_error(unit):
    with unopenable(unit / "a" / "b"), pytest.raises(PermissionError) as raised:
        platform.canonical(str(unit / "a" / "b"))
    assert raised.value.filename == str(unit / "a" / "b")


def test_a_path_behind_a_loop_of_links_stays_as_it_is_spelled(tmp_path):
    (tmp_path / "one").symlink_to(tmp_path / "two")
    (tmp_path / "two").symlink_to(tmp_path / "one")
    assert platform.canonical(str(tmp_path / "one" / "x")) == str(tmp_path / "one" / "x")


def no_final_path(monkeypatch, *names: str) -> None:
    """As on a volume without a drive letter, for the paths with these last names."""
    real = _win32.final_path

    def final_path(handle, shown):
        if os.path.basename(shown).lower() in names:
            raise OSError(errno.EIO, "no path leads to it", str(shown))
        return real(handle, shown)

    monkeypatch.setattr(_win32, "final_path", final_path)


def test_a_unit_that_cannot_be_compared_with_the_used_paths_stays(unit, monkeypatch):
    """Without evidence and size of its own, `reap` would look at the unit, and fail there."""
    used, free = unit / "top", unit / "a" / "b" / "file"
    no_final_path(monkeypatch, used.name)
    ctx = Context.start("demo")
    with child(WAIT, str(used).upper()):
        gone = reap(ctx, [used, free], age=TRACKED, evidence=lambda _: 0.0, size=lambda _: 0)
    ctx.close()
    assert gone == [free] and used.exists()
    [error] = ctx.errors
    assert "no path leads to it" in error


def test_a_unit_that_another_process_is_deleting_counts_as_in_use(tmp_path):
    file = tmp_path / "file"
    file.touch()
    with being_deleted(file):
        assert in_use(file, frozenset())


def test_a_reference_is_an_error_while_the_real_path_of_the_cache_is_not_known(cache, monkeypatch):
    no_final_path(monkeypatch, cache.name.lower())
    archives = Archives(cache)
    (cache / "wheels-v0").mkdir()
    (cache / "wheels-v0" / "link").symlink_to(cache / "archive-v0" / "Name1")
    with pytest.raises(OSError, match="no path leads to it"):
        archives.walk([cache / "wheels-v0"])


def test_an_argument_that_cannot_be_opened_marks_what_is_above_it(unit):
    file = unit / "a" / "b" / "file"
    with child(WAIT, str(file).upper()), unopenable(file):
        paths = used_paths()
    assert in_use(unit, paths) and in_use(unit / "a" / "b", paths)


def test_realpath_reads_a_name_as_it_is(tmp_path):
    (tmp_path / "v1").mkdir()
    os.mkdir(literal(tmp_path, "v1."))
    junction(tmp_path / "junction", tmp_path / "v1")
    assert platform.realpath(tmp_path / "v1.", strict=True) == str(tmp_path / "v1.")
    assert platform.realpath(tmp_path / "junction" / "x") == str(tmp_path / "v1" / "x")
    with pytest.raises(FileNotFoundError):
        platform.realpath(tmp_path / "missing", strict=True)


def test_atime_is_tracked_exactly_where_a_read_moves_it(tmp_path):
    file = tmp_path / "file"
    file.write_text("x")
    set_times(file, (1_000_000, 1_000_000))
    file.read_text()
    assert platform.atime_tracked(tmp_path) == (os.lstat(file).st_atime > 1_000_000)
    with pytest.raises(FileNotFoundError):
        platform.atime_tracked(tmp_path / "missing")


def test_atime_untracked_on_unknown_file_system(tmp_path, monkeypatch):
    monkeypatch.setattr(_win32, "volume", lambda handle: ("exFAT", 0))
    assert platform.atime_tracked(tmp_path) is False


def test_reads_on_the_network_are_not_tracked(tmp_path, network_drive):
    """The server decides whether it records them, and this PC's setting says nothing about it."""
    assert platform.atime_tracked(tmp_path)  # the same directory, here
    letter, share = network_drive
    rest = str(tmp_path)[2:]
    (tmp_path / "link").symlink_to(f"{share}{rest}", target_is_directory=True)
    for path in (f"{letter}{rest}", f"{share}{rest}", tmp_path / "link"):
        assert platform.atime_tracked(Path(path)) is False


@pytest.mark.parametrize("call", ["lstat", "scandir", "realpath"])
def test_a_path_over_the_limit_is_too_long_and_no_bad_value(tmp_path, call):
    """Python gives a ValueError, which a caller that expects an OSError lets through."""

    def scandir(path):
        with platform.scandir(path):
            pass

    calls = {"lstat": platform.lstat, "scandir": scandir, "realpath": platform.realpath}
    with pytest.raises(OSError) as raised:
        calls[call](f"{tmp_path}\\{SMILE * 100}" + "\\x" * 16384)
    assert raised.value.errno == errno.ENAMETOOLONG


def test_the_time_of_a_unit_with_a_path_over_the_limit_is_kept(tmp_path):
    state = State(tmp_path / "chore.json")
    unit = Path(f"{tmp_path}" + "\\x" * 16384)
    state.record(unit, 5.0)
    state.save()
    again = State.load(tmp_path / "chore.json")  # a night that does not see the unit
    again.save()
    assert State.load(tmp_path / "chore.json").last_used(unit) == 5.0


# Quiet reads =====

OLD = (1_000_000_000, 1_500_000_000)


@pytest.fixture
def file(tmp_path):
    path = tmp_path / "file"
    path.write_bytes(b"a\r\nb\x1ac")
    os.utime(path, OLD)
    return path


@pytest.mark.parametrize("read_only", [False, True])
def test_read_quietly_keeps_atime(file, read_only):
    if read_only:
        set_read_only(file)
    try:
        assert platform.atime_tracked(file)  # else the test proves nothing
        with platform.read_quietly(file) as fd:
            assert os.read(fd, 100) == b"a\r\nb\x1ac"
        assert (os.stat(file).st_atime, os.stat(file).st_mtime) == OLD
    finally:
        os.chmod(file, stat.S_IWRITE)


def test_a_reader_that_raises_keeps_the_atime_and_leaves_no_handle(file):
    count = handles()
    with pytest.raises(RuntimeError), platform.read_quietly(file) as fd:
        os.read(fd, 100)
        raise RuntimeError
    assert os.stat(file).st_atime == OLD[0] and handles() == count


def test_a_file_whose_times_may_not_be_written_is_still_read(file):
    with denied(file, "WA"):
        count = handles()
        assert read_foreign(file, 100) == "a\r\nb\x1ac"
        assert handles() == count


@pytest.mark.parametrize("by", ["the ACL", "another process"])
def test_a_refused_quiet_read_is_a_warning(file, capsys, by):
    with denied(file, "RD") if by == "the ACL" else unlistable(file):
        count = handles()
        assert read_foreign(file, 100) is None
        assert handles() == count
    err = capsys.readouterr().err
    assert err.startswith("WARNING:") and f"{file} cannot be read" in err


# Locks =====

LOCK_WHOLE_FILE = """
import ctypes, msvcrt, sys
from ctypes import wintypes
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.LockFileEx.argtypes = [wintypes.HANDLE, *[wintypes.DWORD] * 4, ctypes.c_void_p]
file = open(sys.argv[1], "a+")
at_offset_0 = ctypes.create_string_buffer(32)
flags = int(sys.argv[2]) | 1  # fail at once
got = kernel32.LockFileEx(msvcrt.get_osfhandle(file.fileno()), flags, 0, 2**32 - 1, 2**32 - 1, at_offset_0)
"""
LOCK_REGION = """
import msvcrt, sys
file = open(sys.argv[1], "a+")
try:
    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 0xFFFF)
    got = 1
except OSError:
    got = 0
"""
# What Rust's File::lock and lock_shared do (uv, prek), and pre-commit's file_lock.py.
TOOL_LOCKS = {
    "rust": (LOCK_WHOLE_FILE, 2),
    "rust shared": (LOCK_WHOLE_FILE, 0),
    "pre-commit": (LOCK_REGION,),
}


@pytest.fixture(params=TOOL_LOCKS)
def tool_lock(request):
    return TOOL_LOCKS[request.param]


def test_try_lock_false_while_rust_style_lock_held(tmp_path, tool_lock):
    code, *args = tool_lock
    path = tmp_path / ".lock"
    with child(f"{code}\nassert got\n{WAIT}", path, *args), platform.try_lock(path) as got:
        assert got is False
    with platform.try_lock(path) as got:
        assert got is True


@pytest.mark.parametrize("create", [True, False])
def test_a_lock_file_that_a_process_keeps_to_itself_is_busy(tmp_path, create):
    path = tmp_path / ".lock"
    path.touch()
    with _windows_handle(path, READ, share=0), platform.try_lock(path, create=create) as got:
        assert got is False
    with platform.try_lock(path, create=create) as got:
        assert got is True


def test_a_tool_gets_no_lock_while_we_hold_it_and_gets_it_after(tmp_path, tool_lock):
    code, *args = tool_lock
    path = tmp_path / ".lock"
    ask = [sys.executable, "-c", f"{code}\nprint(got)", str(path), *map(str, args)]
    tool = lambda: subprocess.run(ask, check=True, capture_output=True, text=True).stdout
    with platform.try_lock(path) as got:
        assert got is True and tool() == "0\n"
        with platform.try_lock(path) as second:
            assert second is False
        assert tool() == "0\n"  # the refused one took nothing away
    assert tool() == "1\n"


def test_a_held_lock_does_not_stop_a_delete_of_the_file(tmp_path):
    path = tmp_path / ".lock"
    with platform.try_lock(path) as got:
        assert got is True
        os.unlink(path)
    assert not path.exists()


def test_a_lock_error_that_is_no_violation_is_raised(tmp_path, monkeypatch):
    path = tmp_path / ".lock"
    path.touch()
    count = handles()

    def fail(*args):
        ctypes.set_last_error(1)
        return 0

    monkeypatch.setattr(_win32._kernel32, "LockFileEx", fail)
    with pytest.raises(OSError) as raised, platform.try_lock(path):
        pass
    assert raised.value.winerror == 1 and raised.value.filename == str(path)
    assert handles() == count


def test_a_lock_leaves_no_handle(tmp_path):
    path = tmp_path / ".lock"
    with platform.try_lock(path):
        pass
    count = handles()
    with platform.try_lock(path):
        pass
    with hold_lock(path), platform.try_lock(path) as got:
        assert got is False
    assert handles() == count


# Loaded files =====


@pytest.mark.parametrize("length", [100, 239, 260, 600])
def test_a_loaded_dll_is_found_at_any_length(tmp_path, length):
    unit = directory = tmp_path / "unit"
    while len(str(directory / "n.dll")) < length:
        directory /= "d" * min(100, max(1, length - len(str(directory / "n.dll")) - 1))
    dll = dll_in(long_path(directory))
    with loading(dll):
        assert platform.holds_loaded_file(unit)
    assert not platform.holds_loaded_file(unit)


@pytest.mark.parametrize("first", ["archive", "venv"])
def test_a_dll_with_two_names_is_found_by_both(tmp_path, first):
    """As uv's hard links. Windows calls it by the name that was loaded first."""
    archive = dll_in(tmp_path / "archive")
    (tmp_path / "venv").mkdir()
    venv = tmp_path / "venv" / "n.dll"
    os.link(archive, venv)
    one, two = (archive, venv) if first == "archive" else (venv, archive)
    with loading(one) as earlier, loading(two):
        earlier.stdin.close()
        earlier.wait()
        assert platform.holds_loaded_file(archive.parent)
        assert platform.holds_loaded_file(venv.parent)


def test_a_dll_whose_directory_was_renamed_is_found(tmp_path):
    with loading(dll_in(tmp_path / "before" / "sub")):
        os.rename(tmp_path / "before", tmp_path / "after")
        dll_in(tmp_path / "before" / "sub")
        assert platform.holds_loaded_file(tmp_path / "after")
        assert not platform.holds_loaded_file(tmp_path / "before")


def test_a_read_only_dll_is_found_and_keeps_its_attribute(tmp_path):
    dll = dll_in(tmp_path / "unit")
    set_read_only(dll)
    try:
        with loading(dll):
            assert platform.holds_loaded_file(dll.parent)
        assert not platform.holds_loaded_file(dll.parent) and read_only(dll)
    finally:
        os.chmod(dll, stat.S_IWRITE)


def test_a_dll_that_may_not_be_read_is_found(tmp_path):
    dll = dll_in(tmp_path / "unit")
    with loading(dll), denied(dll, "RD"):
        with pytest.raises(PermissionError):
            dll.read_bytes()
        assert platform.holds_loaded_file(dll.parent)
    with denied(dll, "RD"):
        assert not platform.holds_loaded_file(dll.parent)


def test_a_running_program_is_found(tmp_path):
    program = program_in(tmp_path / "unit" / "sub")
    with running(program):
        assert platform.holds_loaded_file(tmp_path / "unit")
        assert not platform.holds_loaded_file(dll_in(tmp_path / "other").parent)
    assert not platform.holds_loaded_file(tmp_path / "unit")


def test_a_unit_that_is_one_file_is_found(tmp_path):
    dll = dll_in(tmp_path / "cache")
    with loading(dll):
        assert platform.holds_loaded_file(dll)
    assert not platform.holds_loaded_file(dll)


def test_a_dll_loaded_by_a_short_name_is_found(tmp_path):
    dll = dll_in(tmp_path / "LongDirectory")
    run = ["fsutil", "file", "setshortname", str(dll.parent), "SHORTU"]
    subprocess.run(run, check=True, capture_output=True)
    with loading(tmp_path / "SHORTU" / "n.dll"):
        assert platform.holds_loaded_file(dll.parent)


@pytest.fixture
def second_letter(free_letter):
    """Another drive letter for the volume of C:."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    target = ctypes.create_unicode_buffer(32768)
    raw_target, exact_remove = 0x1, 0x1 | 0x2 | 0x4
    assert kernel32.QueryDosDeviceW("C:", target, len(target))
    assert kernel32.DefineDosDeviceW(raw_target, free_letter, target.value)
    yield free_letter
    assert kernel32.DefineDosDeviceW(exact_remove, free_letter, target.value)


def test_a_dll_loaded_by_a_second_drive_letter_is_found(tmp_path, second_letter):
    assert tmp_path.drive == "C:"
    dll = dll_in(tmp_path / "unit")
    other = Path(f"{second_letter}{str(dll)[2:]}")
    with loading(other):
        assert platform.holds_loaded_file(dll.parent)
    with loading(dll):
        assert platform.holds_loaded_file(other.parent)


@pytest.mark.parametrize("name", ["unit.", "unit ", f"{SMILE}unit"])
def test_a_dll_below_a_name_that_win32_would_change_is_found(tmp_path, name):
    """Loaded by a hard link: LoadLibrary drops the final dot of a directory at any spelling."""
    os.link(dll_in(Path(literal(tmp_path, name))), tmp_path / "venv.dll")
    lookalike = dll_in(tmp_path / "unit").parent
    with loading(tmp_path / "venv.dll"):
        assert platform.holds_loaded_file(tmp_path / name)
        assert not platform.holds_loaded_file(lookalike)


def test_a_file_that_a_process_keeps_to_itself_is_found(unit):
    with unlistable(unit / "a" / "b" / "file"):
        assert platform.holds_loaded_file(unit)
    assert not platform.holds_loaded_file(unit)


def test_a_dll_that_many_processes_use_is_found():
    """The list of the processes is longer than the first buffer for it."""
    assert platform.holds_loaded_file(Path(os.environ["SYSTEMROOT"], "System32", "ntdll.dll"))


def test_links_are_not_followed_to_loaded_files(tmp_path, unit):
    dll = dll_in(tmp_path / "outside")
    (unit / "file-link").symlink_to(dll)
    (unit / "dir-link").symlink_to(dll.parent, target_is_directory=True)
    junction(unit / "junction", dll.parent)
    with loading(dll):
        for path in (unit, unit / "file-link", unit / "dir-link", unit / "junction"):
            assert not platform.holds_loaded_file(path)


def test_an_entry_that_cannot_be_opened_by_any_program_is_no_loaded_file(unit):
    """A socket is one: an open that follows it fails, and not for a missing right."""
    af_unix = 0x80000023
    set_reparse_data(unit / "a" / "b" / "file", af_unix, b"")
    with pytest.raises(OSError):
        (unit / "a" / "b" / "file").read_bytes()
    assert not platform.holds_loaded_file(unit)


def test_a_loaded_dll_that_is_renamed_before_its_open_keeps_the_unit(tmp_path, monkeypatch):
    """As an updater does. The listing that was read has only the old name."""
    dll = dll_in(tmp_path / "unit")
    with loading(dll):
        renamed = before(monkeypatch, _win32, "open_file", lambda: os.rename(dll, f"{dll}.old"))
        with pytest.raises(InUse):
            platform.holds_loaded_file(dll.parent)
        assert renamed()


@pytest.mark.parametrize("what", ["a file", "a directory", "a unit of one file"])
def test_what_is_gone_after_it_was_found_keeps_the_unit(unit, monkeypatch, what):
    file, directory = unit / "a" / "b" / "file", unit / "a" / "b"
    if what == "a directory":
        rename = lambda: os.rename(directory, directory.with_name("c"))
        listed = lambda path: str(path).endswith("b")
        gone = before(monkeypatch, os, "scandir", rename, listed)
    else:
        opened = lambda name, *_: name.endswith("file")
        gone = before(monkeypatch, _win32, "open_file", file.unlink, opened)
    with pytest.raises(InUse):
        platform.holds_loaded_file(file if what == "a unit of one file" else unit)
    assert gone()


def test_a_file_that_is_gone_at_its_first_open_is_not_asked_about_again(unit, monkeypatch):
    """By then the name can belong to a new file, as after an updater."""

    def gone():
        raise _win32.error(2, unit / "a" / "b" / "file")

    opened = lambda name, *_: name.endswith("file")
    answered = before(monkeypatch, _win32, "open_file", gone, opened)
    with pytest.raises(InUse):
        platform.holds_loaded_file(unit)
    assert answered()


def test_a_unit_that_is_missing_holds_no_loaded_file(tmp_path):
    assert not platform.holds_loaded_file(tmp_path / "missing")


@pytest.mark.parametrize("is_dir", [False, True], ids=["a file", "a directory"])
def test_a_listed_name_that_windows_cannot_open_is_no_loaded_file(unit, monkeypatch, is_dir):
    """As a name that another system left on FAT. It is not gone, and no program can open it."""
    real = _windows.scandir

    @contextmanager
    def scandir(path):
        name = "a|b"
        extra = SimpleNamespace(
            name=name, path=os.path.join(path, name),
            is_symlink=lambda: False, is_dir=lambda **_: is_dir,
        )  # fmt: skip
        with real(path) as entries:
            yield itertools.chain([extra], entries)

    monkeypatch.setattr(_windows, "scandir", scandir)
    assert not platform.holds_loaded_file(unit)


def test_a_directory_that_cannot_be_listed_is_an_error(unit):
    with denied(unit / "a" / "b", "RD"), pytest.raises(PermissionError) as raised:
        platform.holds_loaded_file(unit)
    assert raised.value.filename == str(unit / "a" / "b")


@pytest.mark.parametrize(
    "name",
    [".housekeeping-trash", f".housekeeping-trash-{HEX16}", f".housekeeping-trash-{HEX16}-claimed"],
)
def test_what_housekeeping_left_in_a_unit_is_not_asked_about(unit, name):
    own = dll_in(unit / "a" / name).parent
    with loading(own / "n.dll"):
        assert not platform.holds_loaded_file(unit)
    with denied(own, "RD"):
        assert not platform.holds_loaded_file(unit)


def test_a_file_of_which_windows_cannot_say_who_uses_it_is_an_error(unit, monkeypatch):
    monkeypatch.setattr(_win32, "_NtQueryInformationFile", no_answer)
    assert not platform.holds_loaded_file(unit)  # no file there that a process can load
    dll = dll_in(unit)
    with pytest.raises(OSError) as raised:
        platform.holds_loaded_file(unit)
    assert raised.value.filename == str(dll) and not isinstance(raised.value, FileNotFoundError)


def test_a_unit_on_a_share_is_left_to_the_move(tmp_path, network_drive):
    letter, _ = network_drive
    dll = dll_in(tmp_path / "unit")
    unit = Path(f"{letter}{str(dll.parent)[2:]}")
    with loading(unit / dll.name):
        assert not platform.holds_loaded_file(unit)
        with pytest.raises(InUse):
            platform.move(unit, unit.with_name("moved"))


def test_the_check_for_loaded_files_leaves_the_atime_and_no_handle(unit):
    dll = dll_in(unit)
    files = [dll, unit / "top"]
    for file in files:
        os.utime(file, OLD)
    platform.holds_loaded_file(unit)
    count = handles()
    platform.holds_loaded_file(unit)
    assert handles() == count
    assert [os.stat(file).st_atime for file in files] == [OLD[0]] * 2


def test_a_file_whose_times_may_not_be_written_is_asked_about_and_not_read(unit):
    """A read would move its atime, and the idle rule would take the check for a use."""
    dll = dll_in(unit)
    os.utime(dll, OLD)
    with denied(dll, "WA"):
        assert platform.atime_tracked(dll)  # else the test proves nothing
        assert not platform.holds_loaded_file(unit)
        assert os.stat(dll).st_atime == OLD[0]
        with loading(dll):
            assert platform.holds_loaded_file(unit)


def dlls_in(directory: Path, count: int) -> list[Path]:
    """DLLs of their own, listed in the order of their numbers."""
    first = dll_in(directory)
    copies = [directory / f"{number:02}.dll" for number in range(count)]
    for copy in copies:
        shutil.copyfile(first, copy)
    first.unlink()
    return copies


@pytest.mark.parametrize("position", [0, 20, 39])
def test_a_loaded_dll_among_more_files_than_are_asked_at_once_is_found(tmp_path, position):
    dlls = dlls_in(tmp_path / "unit", 40)
    with loading(dlls[position]):
        platform.holds_loaded_file(tmp_path / "unit")  # what a first call keeps open
        before = handles(), threading.active_count()
        assert platform.holds_loaded_file(tmp_path / "unit")
        assert (handles(), threading.active_count()) == before
    assert not platform.holds_loaded_file(tmp_path / "unit")


def test_one_file_among_many_that_cannot_be_asked_about_is_an_error(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    dll = dll_in(unit)
    for number in range(40):
        (unit / f"{number:02}").write_text("x")
    monkeypatch.setattr(_win32, "_NtQueryInformationFile", no_answer)
    threads = threading.active_count()
    with pytest.raises(OSError) as raised:
        platform.holds_loaded_file(unit)
    assert raised.value.filename == str(dll) and threading.active_count() == threads


def ask_two_together(monkeypatch) -> list:
    """Hold each question of another thread until a second one is asked, and both files open until
    both have their answers. Return the list that gets one item per question held so.

    Where no second one can be asked meanwhile, none is held.
    """
    caller, two, held = threading.current_thread(), threading.Barrier(2), []
    real, real_wait = _win32._NtQueryInformationFile, _windows.wait
    threads = set(threading.enumerate())

    def wait(*args, **kwargs):
        # The caller queues nothing more until a question ends, and a pool has started its
        # threads for what is queued.
        if len(set(threading.enumerate()) - threads) < 2:
            two.abort()
        return real_wait(*args, **kwargs)

    def ask(*args):
        if threading.current_thread() is caller:
            return real(*args)
        try:
            two.wait()
        except threading.BrokenBarrierError:
            return real(*args)
        held.append(args)
        status = real(*args)
        two.wait()
        return status

    monkeypatch.setattr(_windows, "wait", wait)
    monkeypatch.setattr(_win32, "_NtQueryInformationFile", ask)
    return held


def test_two_files_are_asked_at_the_same_time(tmp_path, monkeypatch):
    dlls_in(tmp_path / "unit", 2)
    held = ask_two_together(monkeypatch)
    assert not platform.holds_loaded_file(tmp_path / "unit")
    assert len(held) == 2


def test_two_names_of_one_file_asked_at_the_same_time_are_no_use_of_it(tmp_path, monkeypatch):
    """As Cargo's hard links. Windows counts each open handle, so each question sees the other's."""
    dll = dll_in(tmp_path / "unit")
    os.link(dll, dll.with_name("m.dll"))
    held = ask_two_together(monkeypatch)
    assert not platform.holds_loaded_file(dll.parent)
    assert len(held) == 2


def test_no_file_is_asked_about_after_a_loaded_one_and_at_most_8_are_queued(monkeypatch):
    taken, release = [], threading.Event()
    real_wait = _windows.wait

    def files():
        for number in range(40):
            taken.append(number)
            yield str(number)

    def users_of(file):
        if file == "0":  # the loaded one
            return (0,)
        release.wait()
        return ()

    def wait(*args, **kwargs):
        done = real_wait(*args, **kwargs)  # the first time, only "0" can be done
        release.set()
        return done

    monkeypatch.setattr(_windows, "_users_of", users_of)
    monkeypatch.setattr(_windows, "wait", wait)
    assert _windows._any_has_users(files())
    assert len(taken) == 8


def test_a_dll_that_this_process_has_loaded_is_found(tmp_path):
    dll = dll_in(tmp_path / "unit")
    free = ctypes.WinDLL("kernel32").FreeLibrary
    free.argtypes = [wintypes.HMODULE]
    library = ctypes.WinDLL(str(dll))
    try:
        assert platform.holds_loaded_file(dll.parent)
    finally:
        assert free(library._handle)


@pytest.fixture
def night(monkeypatch):
    """One whole run at a time, with the real in-use check."""

    def run(at: float, unit: Path):
        monkeypatch.setenv("HOUSEKEEPING_NOW", str(at))
        ctx = Context.start("demo")
        try:
            result = reap(ctx, [unit], idle=TRACKED)
            ctx.state.save()
        finally:
            ctx.close()
        return ctx, result

    return run


@pytest.mark.parametrize("by", ["a DLL", "a program"])
def test_a_unit_with_a_loaded_file_stays_until_its_process_ends(
    tmp_path, night, monkeypatch, capsys, by
):
    day, now = 86400, time.time() + 60
    if by == "a DLL":
        file, venv = dll_in(tmp_path / "cache" / "unit"), tmp_path / "venv.dll"
        os.link(file, venv)
        using = loading(venv)
    else:
        file = program_in(tmp_path / "cache" / "unit")
        using = running(file)
    unit = file.parent
    with using:
        assert night(now, unit)[1] == []
        with monkeypatch.context() as patch:
            patch.setenv("HOUSEKEEPING_DRY_RUN", "1")
            ctx, result = night(now + 3 * day, unit)
        assert result == [] and ctx.errors == []
        assert f"kept {unit}: in use" in capsys.readouterr().err
        ctx, result = night(now + 3 * day, unit)
        assert result == [] and ctx.errors == [] and file.exists()
        assert f"kept {unit}: in use" in capsys.readouterr().err
        assert ctx.state.last_used(unit) == now + 3 * day
    ctx, result = night(now + 7 * day, unit)
    assert result == [unit] and ctx.errors == [] and not unit.exists()


# The snapshot of used paths =====


def program_in(directory: Path) -> Path:
    directory.mkdir(parents=True)
    return Path(
        shutil.copy(
            Path(os.environ["SYSTEMROOT"], "System32", "cmd.exe"), directory / "LongTool.exe"
        )
    )


@pytest.fixture
def owner():
    return psutil.Process().username()


class Proc:
    """A process that gives the stated answers. An exception is raised, and a missing one is {}."""

    def __init__(self, pid=77, **answers):
        self.pid = pid
        self._answers = {"name": "tool", "cwd": None, "cmdline": []}
        self._answers |= answers

    def __getattr__(self, name):
        def call():
            answer = self._answers[name]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return call


@pytest.fixture
def processes(monkeypatch):
    return lambda *procs: monkeypatch.setattr(psutil, "process_iter", lambda: iter(procs))


def test_used_paths_has_the_working_directory(tmp_path):
    work = tmp_path / "Work" / "Unit"
    work.mkdir(parents=True)
    with child(WAIT, cwd=str(work).lower()):
        paths = used_paths()
    for path in (work, *work.parents):
        assert str(path) in paths


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_a_working_directory_behind_a_link_uses_the_link_and_the_directory(tmp_path, kind):
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    link.symlink_to(real, target_is_directory=True) if kind == "symlink" else junction(link, real)
    with child(WAIT, cwd=link):
        paths = used_paths()
    assert in_use(real, paths) and in_use(link, paths)


SPELLINGS = {
    "as it is": lambda path: path,
    "another case": str.upper,
    "slashes": lambda path: path.replace("\\", "/"),
    "extended": lambda path: f"\\\\?\\{path}",
    "device": lambda path: f"\\\\.\\{path}",
    "slash at the end": lambda path: f"{path}\\",
    "a dot that Win32 drops": lambda path: f"{path}.",
}


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_an_argument_in_any_spelling_marks_the_unit(unit, spelling):
    with child(WAIT, SPELLINGS[spelling](str(unit / "a"))):
        paths = used_paths()
    assert in_use(unit, paths) and in_use(unit / "a", paths) and not in_use(unit / "top", paths)


def test_dotdot_after_a_link_in_an_argument_resolves_by_text(tmp_path):
    """As Windows does it. POSIX goes through the link first."""
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "x").mkdir()
    for parent in ("real", "x"):
        (tmp_path / parent / "f").write_text(parent)
    (tmp_path / "x" / "link").symlink_to(tmp_path / "real" / "sub", target_is_directory=True)
    argument = f"{tmp_path}\\x\\link\\..\\f"
    assert Path(argument).read_text() == "x"
    with child(WAIT, argument):
        paths = used_paths()
    assert in_use(tmp_path / "x", paths) and not in_use(tmp_path / "real", paths)


def test_an_argument_in_a_loop_of_links_ends(tmp_path, processes, owner):
    (tmp_path / "one").symlink_to(tmp_path / "two")
    (tmp_path / "two").symlink_to(tmp_path / "one")
    (tmp_path / "self").symlink_to(tmp_path / "self" / "below", target_is_directory=True)
    cwd = str(tmp_path / "self")
    arguments = [str(tmp_path / name / "x") for name in ("one", "self")]
    processes(Proc(username=owner, cwd=cwd, cmdline=arguments))
    assert in_use(tmp_path / "self", platform.used_paths())


def test_a_path_without_a_drive_is_not_taken_for_one_on_this_drive(tmp_path, processes, owner):
    rooted = str(program_in(tmp_path / "unit"))[2:]
    processes(Proc(username=owner, cmdline=[rooted]))
    assert platform.used_paths() == frozenset()


# Paths that must not be touched -----


@contextmanager
def pipe():
    """A pipe that nobody has opened. Yield its name and a function that says if a client came."""
    name = f"claude-housekeeping-test-{os.getpid()}"
    duplex, overlapped = 0x3, 0x40000000
    handle = _winapi.CreateNamedPipe(
        f"\\\\.\\pipe\\{name}", duplex | overlapped, 0, 1, 512, 512, 0, 0
    )

    def touched() -> bool:
        try:
            wait = _winapi.ConnectNamedPipe(handle, overlapped=True)
        except BrokenPipeError:  # a client came and went
            return True
        came = _winapi.WaitForSingleObject(wait.event, 0) == _winapi.WAIT_OBJECT_0
        if not came:
            wait.cancel()
            wait.GetOverlappedResult(True)
        return came

    try:
        yield name, touched
    finally:
        _winapi.CloseHandle(handle)


@pytest.fixture
def letter_of_pipes(free_letter):
    """A drive letter that leads to the pipes of this machine, over the network."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    target, exact_remove = "\\\\localhost\\pipe", 0x2 | 0x4
    assert kernel32.DefineDosDeviceW(0, free_letter, target)
    yield free_letter
    assert kernel32.DefineDosDeviceW(exact_remove, free_letter, target)


@pytest.mark.parametrize(
    "way",
    [
        "device",
        "extended",
        "share",
        "extended share",
        "letter",
        "link",
        "a link that is passed twice",
        "as many links as Windows follows",
    ],
)
def test_an_argument_on_the_network_or_a_device_is_not_touched(
    tmp_path, processes, owner, letter_of_pipes, way
):
    """The pipe stands for a server that does not answer: it sees every open of its path."""
    (tmp_path / "link").symlink_to("\\\\localhost\\pipe", target_is_directory=True)
    turn = tmp_path / "turn"
    turn.mkdir()
    (tmp_path / "again").symlink_to(turn, target_is_directory=True)
    (turn / "x").symlink_to(tmp_path / "again" / "y", target_is_directory=True)
    (turn / "y").symlink_to("\\\\localhost\\pipe", target_is_directory=True)
    (tmp_path / "1").symlink_to("\\\\localhost\\pipe", target_is_directory=True)
    for number in range(2, 63):  # one more, and Windows does not open the target
        (tmp_path / f"{number}").symlink_to(tmp_path / f"{number - 1}", target_is_directory=True)
    start = {
        "device": "\\\\.\\pipe",
        "extended": "\\\\?\\pipe",
        "share": "\\\\localhost\\pipe",
        "extended share": "\\\\?\\UNC\\localhost\\pipe",
        "letter": letter_of_pipes,
        "link": str(tmp_path / "link"),
        "a link that is passed twice": str(tmp_path / "again" / "x"),
        "as many links as Windows follows": str(tmp_path / "62"),
    }[way]
    with pipe() as (name, touched):
        path = f"{start}\\{name}"
        processes(Proc(username=owner, cwd=path, cmdline=[path]))
        platform.used_paths()
        assert not touched()
    with pipe() as (name, touched):  # an open does show
        os.path.lexists(f"{start}\\{name}")
        assert touched()


@pytest.mark.parametrize("source", ["cwd", "cmdline"])
@pytest.mark.parametrize("by", ["letter", "share", "extended", "link"])
def test_a_path_on_the_network_has_the_form_that_its_unit_gets(
    unit, tmp_path, processes, owner, network_drive, source, by
):
    letter, share = network_drive
    assert unit.drive == "C:"
    rest = str(unit)[2:]
    (tmp_path / "link").symlink_to(f"{share}{rest}", target_is_directory=True)
    start = {
        "letter": f"{letter}{rest}",
        "share": f"{share}{rest}",
        "extended": f"\\\\?\\unc{share[1:]}{rest}",  # Windows takes UNC in any case
        "link": tmp_path / "link",
    }[by]
    path = f"{start}\\a"
    processes(Proc(username=owner, **{source: [path] if source == "cmdline" else path}))
    paths = used_paths()
    for root in (letter, share):
        assert in_use(Path(f"{root}{rest}"), paths)


@pytest.mark.parametrize("used", ["program", "directory"])
def test_the_move_refuses_a_unit_on_the_network_that_is_in_use(tmp_path, network_drive, used):
    """What the snapshot can miss there, because it compares the paths as text."""
    letter, _ = network_drive
    program = program_in(tmp_path / "unit" / "sub")
    unit = Path(f"{letter}{str(tmp_path)[2:]}\\unit")
    if used == "program":
        using = running(unit / "sub" / program.name)
    else:
        using = running(program_in(tmp_path / "other"), cwd=unit / "sub")
    with using, pytest.raises(InUse):
        platform.move(unit, unit.with_name("moved"))
    platform.move(unit, unit.with_name("moved"))


# Whose processes count -----


def blind_lines(capsys) -> list[str]:
    return [line for line in capsys.readouterr().err.splitlines() if "cannot see" in line]


def test_a_process_of_another_user_is_ignored(unit, processes, capsys):
    argument = [str(unit)]
    processes(Proc(username="NT AUTHORITY\\SYSTEM", cmdline=argument, cwd=psutil.AccessDenied(77)))
    assert platform.used_paths() == frozenset() and blind_lines(capsys) == []


@pytest.mark.parametrize(
    "error", [psutil.AccessDenied(77), OSError(None, "no mapping", None, 1332)]
)
def test_a_process_whose_owner_is_not_known_counts_and_is_logged(unit, processes, capsys, error):
    processes(
        Proc(username=error, cmdline=["tool", str(unit)]),
        Proc(pid=78, username=error, cwd=psutil.AccessDenied(78)),
        Proc(pid=79, username=error, name="other"),
    )
    assert platform.used_paths() == {str(unit)}
    [line] = blind_lines(capsys)
    assert "3 processes" in line and line.endswith(": other, tool") and str(unit) not in line


@pytest.mark.parametrize("source", ["cwd", "cmdline"])
def test_a_process_that_denies_a_source_is_logged_once_without_its_arguments(
    unit, processes, owner, capsys, source
):
    answers = {"cmdline": ["tool", "--token=secret", str(unit)]}
    processes(Proc(username=owner, **answers | {source: psutil.AccessDenied(77)}))
    assert in_use(unit, platform.used_paths()) == (source != "cmdline")
    [line] = blind_lines(capsys)
    assert "process 77 (tool)" in line and "secret" not in line


def test_a_process_that_is_gone_is_skipped(processes, owner, capsys):
    gone = psutil.NoSuchProcess(77)
    processes(
        Proc(username=gone),
        Proc(username=owner, cwd=gone, cmdline=gone),
    )
    assert platform.used_paths() == frozenset() and blind_lines(capsys) == []


def test_the_check_is_unknown_when_this_user_is_not_known(monkeypatch):
    def fail(self):
        raise psutil.AccessDenied(1)

    monkeypatch.setattr(psutil.Process, "username", fail)
    with pytest.raises(InUseUnknown):
        platform.used_paths()


# References =====


@pytest.fixture
def cache(tmp_path):
    root = tmp_path / "Uv"
    (root / "archive-v0" / "Name1" / "inner").mkdir(parents=True)
    (root / "links").mkdir()
    return root


def archive_by(cache: Path, target: str) -> Path | None:
    link = cache / "links" / "link"
    link.symlink_to(target, target_is_directory=True)
    try:
        return Archives(cache).archive_of(link)
    finally:
        link.unlink()


def test_archive_of_finds_the_archive_through_an_absolute_link_and_a_junction(cache, tmp_path):
    archive = cache / "archive-v0" / "Name1"
    assert archive_by(cache, str(archive)) == archive
    assert Archives(cache).archive_of(junction(cache / "links" / "j", archive)) == archive
    junction(tmp_path / "alias", cache)  # another way to the cache, and to its links
    assert archive_by(cache, str(tmp_path / "alias" / "archive-v0" / "Name1")) == archive
    through = Archives(tmp_path / "alias")
    for path in (tmp_path / "alias", cache):
        assert through.archive_of(path / "links" / "j") == tmp_path / "alias" / archive.relative_to(
            cache
        )


@pytest.mark.parametrize(
    "target",
    [
        "{cache}\\archive-v0\\Name1\\",
        "\\\\?\\{cache}\\archive-v0\\Name1",
        "{upper}\\ARCHIVE-V0\\NAME1",
        "{rooted}\\archive-v0\\Name1",
        "..\\archive-v0\\Name1",
        "..\\archive-v0\\Name1\\",
        "..\\ARCHIVE-v0\\name1\\inner",
        "..\\archive-v0\\Name1\\inner\\..",
        "..\\links\\..\\archive-v0\\Name1\\.",
        "../archive-v0/Name1",
    ],
)
def test_archive_of_reads_every_form_of_a_windows_target(cache, target):
    target = target.format(cache=cache, upper=str(cache).upper(), rooted=str(cache)[2:])
    found = archive_by(cache, target)
    assert found is not None and str(found) == str(cache / "archive-v0" / "Name1")


@pytest.mark.parametrize("target", ["{drive}\\", "..", "..\\archive-v0", "\\", "."])
def test_archive_of_a_windows_target_that_is_no_archive_is_none(cache, target):
    assert archive_by(cache, target.format(drive=cache.drive)) is None


@pytest.mark.parametrize("name", ["Name1.", "Name1 ", "n" * 200])
def test_a_reference_to_a_name_that_win32_would_change_is_found(cache, name):
    """A dot or a space at the end leads to the lookalike `Name1`, and a long path to nothing."""
    archive = cache / "archive-v0" / name
    os.mkdir(literal(archive))
    link = cache / "links" / f"{name}"  # the name of the link itself is as bad
    os.symlink(literal(archive), literal(link), target_is_directory=True)
    (cache / "links" / "Name1").mkdir(exist_ok=True)
    archives = Archives(cache)
    assert str(archives.archive_of(link)) == str(archive)
    assert {str(path) for path in archives.walk([cache / "links"])} == {str(archive)}
    with pytest.raises(Doubt):
        archives.check_names([archive], [])
    os.rmdir(literal(archive))
    archives.check_names([archive], [])  # gone, and the lookalike does not count


@pytest.mark.parametrize("name", ["Uv.", "u" * 200])
def test_resolve_root_reads_a_name_as_it_is(tmp_path, name):
    (tmp_path / "Uv").mkdir()
    root = tmp_path / name / ("below" * 20)
    os.makedirs(literal(root))
    os.symlink(literal(root), tmp_path / "link", target_is_directory=True)
    assert str(units.resolve_root(root)) == str(root)
    assert str(units.resolve_root(tmp_path / "link")) == str(root)


@pytest.mark.parametrize("name", ["missing letter", "share", "missing share"])
def test_a_link_by_a_name_that_says_little_leads_away(cache, tmp_path, name):
    """The letter can belong to another session, and the share can be a directory of this machine."""
    target = names_that_say_little(cache / "archive-v0" / "Name1")[name]
    (tmp_path / "last").symlink_to(target, target_is_directory=True)
    (tmp_path / "through").symlink_to(tmp_path / "last", target_is_directory=True)
    link = cache / "links" / "link"
    for way in (target, tmp_path / "through"):
        link.symlink_to(way, target_is_directory=True)
        archives = Archives(cache)
        assert archives.leads_away(link) and archives.archive_of(link) is None
        link.unlink()


def test_a_link_on_this_machine_does_not_lead_away(cache, tmp_path):
    for target in (cache / "archive-v0" / "Name1", "..\\archive-v0", tmp_path / "missing"):
        link = cache / "links" / "link"
        link.symlink_to(target, target_is_directory=True)
        assert not Archives(cache).leads_away(link)
        link.unlink()


def test_a_link_that_leads_away_is_not_followed(cache):
    link = cache / "links" / "link"
    with pipe() as (name, _):
        link.symlink_to(f"\\\\localhost\\pipe\\{name}")  # this looks at the target
    with pipe() as (_, touched):  # it has the same name, and sees an open
        assert Archives(cache).leads_away(link) and Archives(cache).archive_of(link) is None
        assert not touched()


@pytest.mark.parametrize("root", ["letter", "share"])
def test_a_link_from_a_cache_on_a_share(cache, network_drive, root):
    """The share of the cache is known. A disk of this machine may hold the same directory."""
    letter, share = network_drive
    rest = str(cache)[2:]
    there = Path(f"{letter if root == 'letter' else share}{rest}")
    archives, link = Archives(there), there / "links" / "link"
    targets = {
        f"{letter}{rest}\\archive-v0\\Name1": there / "archive-v0" / "Name1",
        f"{share}{rest}\\archive-v0\\Name1": there / "archive-v0" / "Name1",
        "..\\archive-v0\\Name1": there / "archive-v0" / "Name1",
        f"{cache}\\archive-v0\\Name1": None,
    }
    for target, archive in targets.items():
        (cache / "links" / "link").symlink_to(target, target_is_directory=True)
        assert archives.archive_of(link) == archive, target
        assert archives.leads_away(link) == (archive is None), target
        (cache / "links" / "link").unlink()


def test_a_link_by_a_second_drive_letter_is_compared_with_the_cache(cache, second_letter):
    assert cache.drive == "C:"
    other = Path(f"{second_letter}{str(cache)[2:]}")
    environment = cache / "environments-v2" / "env"
    environment.mkdir(parents=True)
    archives, link = Archives(cache), environment / "link"
    for target in (other / "archive-v0" / "Name1", other / "archive-v0" / "Name1" / "inner"):
        link.symlink_to(target, target_is_directory=True)
        assert archives.archive_of(link) == cache / "archive-v0" / "Name1"
        link.unlink()
    for target in (other, other / "links", other / "archive-v0"):
        link.symlink_to(target, target_is_directory=True)
        with pytest.raises(Doubt, match="link"):
            archives.walk([environment], other=archives.outside(environment))
        link.unlink()


def relative_symlink(link: Path, target: str) -> Path:
    """A symlink whose target Windows stores as it is. CreateSymbolicLink would complete it."""
    link.mkdir()
    name, relative = target.encode("utf-16-le"), 1
    data = struct.pack("<4HL", 0, len(name), len(name), len(name), relative) + name * 2
    set_reparse_data(link, 0xA000000C, data)
    return link


@pytest.mark.parametrize("target", ["C:archive-v0\\Name1", "D:Name1"])
def test_a_target_that_depends_on_a_current_directory_keeps_every_archive(cache, target):
    link = relative_symlink(cache / "links" / "link", target)
    with pytest.raises(OSError, match="current directory"):
        Archives(cache).archive_of(link)


def test_a_link_that_only_wsl_can_read_keeps_every_archive(cache):
    path = cache / "links" / "link"
    path.touch()
    set_reparse_data(path, 0xA000001D, struct.pack("<L", 2) + b"../archive-v0/Name1")
    assert platform.is_link(path)
    with pytest.raises(OSError) as raised:
        Archives(cache).archive_of(path)
    assert raised.value.filename == str(path)


def test_a_loop_of_links_names_no_archive(cache):
    (cache / "links" / "loop").symlink_to(cache / "links" / "loop", target_is_directory=True)
    assert archive_by(cache, str(cache / "links" / "loop" / "x")) is None


def test_a_reference_that_cannot_be_resolved_is_an_error(cache, tmp_path):
    """What lies behind the denied directory may lead to an archive."""
    hidden = tmp_path / "hidden"
    (hidden / "sub").mkdir(parents=True)
    junction(hidden / "sub" / "link", cache / "archive-v0")
    target = str(hidden / "sub" / "link" / "Name1")
    assert archive_by(cache, target) == cache / "archive-v0" / "Name1"
    with (
        denied(hidden / "sub" / "link", "RA,RD,X"),
        denied(hidden / "sub", "RD"),
        pytest.raises(PermissionError),
    ):
        archive_by(cache, target)
