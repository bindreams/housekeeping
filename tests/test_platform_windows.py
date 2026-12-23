"""The Windows driver, on the real file system."""

import _winapi
import ctypes
import errno
import os
import shutil
import stat
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from conftest import _windows_handle, before, dir_type, long_path, set_times, unlistable

from housekeeping import platform, trash, units
from housekeeping.config import Config
from housekeeping.evidence import look
from housekeeping.platform import InUse, _win32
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
    buffer = struct.pack("<LHH", 0xA0000003, len(data), 0) + data
    set_reparse_point = 0x900A4
    with _windows_handle(directory, GENERIC_WRITE, flags=OPEN_REPARSE_POINT) as (kernel32, handle):
        kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
        ]  # fmt: skip
        done = wintypes.DWORD()
        if not kernel32.DeviceIoControl(
            handle, set_reparse_point, buffer, len(buffer), None, 0, ctypes.byref(done), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())


def handles() -> int:
    return psutil.Process().num_handles()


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
def running(program: Path):
    """Run the program, a copy of cmd.exe. Its file is mapped as soon as Popen returns."""
    null = subprocess.DEVNULL
    with subprocess.Popen([program], stdin=subprocess.PIPE, stdout=null, stderr=null):
        yield  # the exit closes stdin, and then waits: cmd.exe ends at the end of its input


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


@contextmanager
def child(code: str, *args, **options):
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


def test_a_read_only_entry_is_deleted_where_its_attribute_cannot_be_written(
    tmp_path, unit, config, rest
):
    outside = tmp_path / "outside"
    outside.write_text("x")
    os.link(outside, unit / "a" / "hard-link")
    set_read_only(outside)
    set_read_only(unit / "a")
    with denied(outside, "WA"), denied(unit / "a", "WA"):
        assert remove(unit, config).removed == (0,)
        assert not unit.exists() and rest() == [] and read_only(outside)


def test_a_read_only_program_that_is_running_keeps_its_attribute(unit, monkeypatch):
    """Windows refuses to delete it, with the same error as for the attribute."""
    program = unit / "program.exe"
    shutil.copyfile(os.environ["COMSPEC"], program)
    set_read_only(program)
    seen = watch_read_only(monkeypatch, program)
    with (
        platform.open_dir(unit, grantable=True) as top,
        running(program),
        pytest.raises(PermissionError),
    ):
        top.unlink("program.exe")
    assert set(seen) == {("outside", True)} and read_only(program)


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
        entry = entry.with_name(entry.name + units.CLAIMED_SUFFIX)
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
    outside = make_tree(tmp_path / "outside")
    calls = []

    def swap():
        [entry] = [p.parent for p in tmp_path.glob("**/top") if p.parent != outside] or [None]
        victim = entry and (entry / "a" if name == "a" else entry / "a" / "b")
        try:
            victim.rename(victim.with_name("moved"))
            junction(victim, outside)
        except (OSError, AttributeError) as error:
            calls.append(error)

    # The unit's file `top` stays until the end of the walk, so the hook finds the entry by it.
    monkeypatch.setattr(dir_type(tmp_path), "names", sorted_names(dir_type(tmp_path).names))
    accept = lambda self, *args: step == "names" or args[0] in (name, "file")
    fired = before(monkeypatch, dir_type(tmp_path), step, swap, when=accept)
    try:
        remove(unit, config)
    except Leftover:
        pass
    assert fired() and is_whole(outside)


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


@pytest.mark.parametrize("name", ["top", "empty"])
def test_an_entry_that_another_process_is_deleting_is_in_use(unit, name):
    """Its name stays until the last handle closes. Windows says "access denied" meanwhile."""
    (unit / "empty").mkdir()
    delete = 0x10000
    with (
        platform.open_dir(unit, grantable=True) as top,
        _windows_handle(unit / name, delete) as (kernel32, handle),
    ):
        seen = top.lstat(name)
        kernel32.SetFileInformationByHandle.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]  # fmt: skip
        assert kernel32.SetFileInformationByHandle(handle, 4, ctypes.byref(ctypes.c_ubyte(1)), 1)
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
    assert len(most) == 201 and max(most) <= count + 5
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
