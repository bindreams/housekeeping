import errno
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import WINDOWS, before, dir_type, long_path, set_times, unlistable

from housekeeping import platform
from housekeeping.evidence import Seen, look
from housekeeping.platform import InUse

if not WINDOWS:
    import resource

NOW = 1_000_100.0  # far in the past: the real ctime of every test dir is "in the future"


def touch(path: Path, *, atime: float, mtime: float, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    set_times(path, (atime, mtime))
    return path


def replace_rearm(monkeypatch, tmp_path, fake) -> None:
    """Make the platform's Dir.rearm_atime call fake(name, info)."""
    monkeypatch.setattr(
        dir_type(tmp_path), "rearm_atime", lambda self, name, info: fake(name, info)
    )


def record_rearms(monkeypatch, tmp_path) -> list[str]:
    calls: list[str] = []
    replace_rearm(monkeypatch, tmp_path, lambda name, info: calls.append(name) or True)
    return calls


def test_newest_timestamp_wins(tmp_path):
    unit = tmp_path / "unit"
    touch(unit / "a", atime=1_000_050, mtime=1_000_020, text="12")
    touch(unit / "sub" / "b", atime=1_000_010, mtime=1_000_080, text="345")
    seen = look(unit, now=NOW, reset=False)
    assert seen.last_used == 1_000_080
    assert seen.size == 5
    assert seen.atime_tracked
    assert not seen.unresettable


@pytest.mark.parametrize(
    ("name", "counts"),
    [
        (".housekeeping-trash", False),
        (".housekeeping-trash-0123456789abcdef", False),
        (".housekeeping-trash-0123456789abcdef-claimed", False),
        (".housekeeping-trash-0123456789abcdef-other", True),
    ],
)
@pytest.mark.parametrize("below", ["", "sub"])
def test_what_belongs_to_the_purge_is_no_use(tmp_path, monkeypatch, name, counts, below):
    unit = tmp_path / "unit"
    touch(unit / "sub" / "a", atime=1_000_010, mtime=1_000_010)
    touch(unit / below / name / "dir" / "b", atime=1_000_080, mtime=1_000_020)
    calls = record_rearms(monkeypatch, tmp_path)
    seen = look(unit, now=NOW, reset=True)
    assert seen.last_used == (1_000_080 if counts else 1_000_010)
    assert seen.size == (2 if counts else 1)
    assert ("b" in calls) is counts


def test_a_file_with_more_links_is_no_size_but_is_listed_with_the_links_that_the_walk_met(tmp_path):
    unit = tmp_path / "unit"
    both = touch(unit / "a", atime=1_000_050, mtime=1_000_020, text="12")
    os.link(both, unit / "b")
    half = touch(unit / "c", atime=1_000_050, mtime=1_000_020, text="345")
    os.link(half, tmp_path / "outside")
    touch(unit / "d", atime=1_000_050, mtime=1_000_020, text="6")
    seen = look(unit, now=NOW, reset=False)
    assert seen.size == 1
    assert sorted(seen.linked.values()) == [(1, 2, 3), (2, 2, 2)]


def test_dir_uses_mtime_and_ctime_not_atime(tmp_path):
    unit = tmp_path / "unit"
    unit.mkdir()
    atime = time.time() + 50
    os.utime(unit, (atime, 1_000_010))
    seen = look(unit, now=time.time() + 100, reset=False)
    info = os.lstat(unit)
    assert seen.last_used == max(info.st_mtime, info.st_ctime)
    assert seen.last_used < atime


@pytest.mark.posix
def test_dir_ctime_counts(tmp_path):
    unit = tmp_path / "unit"
    unit.mkdir()
    os.utime(unit, (1_000_000, 1_000_000))
    before = time.time()
    unit.chmod(0o700)  # ctime changes, mtime does not
    seen = look(unit, now=time.time() + 100, reset=False)
    assert seen.last_used is not None and seen.last_used >= before - 1


def test_future_timestamps_ignored(tmp_path):
    unit = tmp_path / "unit"
    touch(unit / "old", atime=1_000_030, mtime=1_000_030)
    touch(unit / "new", atime=1_000_200, mtime=1_000_300)
    assert look(unit, now=NOW, reset=False).last_used == 1_000_030
    only_future = tmp_path / "future"
    touch(only_future / "f", atime=1_000_200, mtime=1_000_300)
    assert look(only_future, now=NOW, reset=False).last_used is None


def test_symlinks_not_followed(tmp_path):
    outside = tmp_path / "outside"
    touch(outside / "file", atime=1_000_090, mtime=1_000_090, text="big file")
    unit = tmp_path / "unit"
    touch(unit / "inside", atime=1_000_030, mtime=1_000_030)
    (unit / "link_file").symlink_to(outside / "file")
    (unit / "link_dir").symlink_to(outside)
    (unit / "loop").symlink_to(unit)
    set_times(unit / "link_file", (1_000_095, 1_000_095))
    seen = look(unit, now=NOW, reset=False)
    assert seen.last_used == 1_000_030
    assert seen.size == 1


def test_symlink_unit_uses_its_own_mtime(tmp_path):
    target = touch(tmp_path / "target", atime=1_000_090, mtime=1_000_090)
    link = tmp_path / "link"
    link.symlink_to(target)
    set_times(link, (1_000_040, 1_000_040))
    seen = look(link, now=NOW, reset=True)
    assert seen.last_used == 1_000_040
    assert seen.size == 0
    assert os.stat(target).st_atime == 1_000_090


def test_reset_never_touches_symlink_targets(tmp_path):
    outside = tmp_path / "outside"
    victim = touch(outside / "victim", atime=1_000_050, mtime=1_000_050)
    unit = tmp_path / "unit"
    touch(unit / "inside", atime=1_000_030, mtime=1_000_030)
    (unit / "link_file").symlink_to(victim)
    (unit / "link_dir").symlink_to(outside)
    look(unit, now=NOW, reset=True)
    assert os.lstat(victim).st_atime_ns == 1_000_050 * 1_000_000_000


def test_directory_swapped_for_symlink_is_not_entered(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    victim = touch(outside / "victim", atime=1_000_050, mtime=1_000_050)
    unit = tmp_path / "unit"
    touch(unit / "sub" / "inside", atime=1_000_030, mtime=1_000_030)
    resets = record_rearms(monkeypatch, tmp_path)

    def swap():  # after the walk checked "sub", before it opens it
        (unit / "sub").rename(unit / "moved")
        (unit / "sub").symlink_to(outside)

    swapped = before(monkeypatch, dir_type(tmp_path), "open", swap)
    seen = look(unit, now=NOW, reset=True)
    assert swapped()
    assert seen.size == 0
    assert "victim" not in resets
    assert os.lstat(victim).st_atime_ns == 1_000_050 * 1_000_000_000


def test_symlink_unit_checks_atime_tracking_of_parent(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(platform, "atime_tracked", lambda path: asked.append(path) or True)
    link = tmp_path / "loop"
    link.symlink_to(link)  # a loop: atime_tracked(link) itself would raise ELOOP
    assert look(link, now=time.time() + 60, reset=True).atime_tracked
    assert asked == [tmp_path]


def test_vanished_unit_is_ignored(tmp_path):
    seen = look(tmp_path / "gone", now=NOW, reset=True)
    assert seen.last_used is None
    assert seen.size == 0


def test_file_vanishing_mid_walk_is_ignored(tmp_path, monkeypatch):
    unit = tmp_path / "unit"
    touch(unit / "keep", atime=1_000_030, mtime=1_000_030)
    touch(unit / "gone", atime=1_000_070, mtime=1_000_070)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path).name == "gone":
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    assert look(unit, now=NOW, reset=False).last_used == 1_000_030


@pytest.mark.macos
def test_reset_on_macos_lowers_atime_and_keeps_mtime(tmp_path):
    unit = tmp_path / "unit"
    file = touch(unit / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    seen = look(unit, now=NOW, reset=True)
    after = os.lstat(file)
    assert seen.last_used == 1_000_050
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_ctime_ns == before.st_ctime_ns
    assert after.st_atime_ns == before.st_mtime_ns - 1_000_000_000


@pytest.mark.macos
def test_reset_skips_file_with_atime_below_mtime(tmp_path):
    file = touch(tmp_path / "unit" / "f", atime=1_000_010, mtime=1_000_050)
    before = os.lstat(file)
    assert look(file.parent, now=NOW, reset=True).last_used == 1_000_050
    assert os.lstat(file).st_atime_ns == before.st_atime_ns


@pytest.mark.macos
def test_read_after_reset_is_seen(tmp_path):
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    now = time.time() + 60
    assert look(file, now=now, reset=True).last_used == 1_000_050
    assert look(file, now=now, reset=False).last_used == 1_000_050  # no read yet
    file.read_bytes()
    seen = look(file, now=now, reset=False)
    assert seen.last_used is not None and seen.last_used > time.time() - 60


@pytest.mark.macos
def test_reset_of_subsecond_mtime_targets_epoch(tmp_path):
    file = tmp_path / "f"
    file.write_text("x")
    os.utime(file, ns=(500_000_000, 500_000_000))
    seen = look(file, now=NOW, reset=True)
    assert not seen.unresettable
    assert os.lstat(file).st_atime_ns == 0
    file.read_bytes()
    assert os.lstat(file).st_atime > 1_000_000_000  # APFS saw the read


@pytest.mark.macos
def test_mtime_at_epoch_cannot_be_reset(tmp_path):
    file = tmp_path / "f"
    file.write_text("x")
    os.utime(file, ns=(0, 0))
    seen = look(file, now=NOW, reset=True)
    assert seen.unresettable
    assert os.lstat(file).st_atime_ns == 0


@pytest.mark.linux
def test_no_reset_on_linux(tmp_path):
    file = touch(tmp_path / "unit" / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    assert look(file.parent, now=NOW, reset=True).last_used == 1_000_050
    assert os.lstat(file).st_atime_ns == before.st_atime_ns


def test_no_writes_without_reset(tmp_path, monkeypatch):
    calls = record_rearms(monkeypatch, tmp_path)
    file = touch(tmp_path / "unit" / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    look(file.parent, now=NOW, reset=False)
    after = os.lstat(file)
    assert calls == []
    assert (after.st_atime_ns, after.st_mtime_ns) == (before.st_atime_ns, before.st_mtime_ns)


def test_reset_rearms_each_file_that_was_read(tmp_path, monkeypatch):
    calls = []
    replace_rearm(monkeypatch, tmp_path, lambda name, info: calls.append((name, info)) or True)
    unit = tmp_path / "unit"
    touch(unit / "f", atime=1_000_060, mtime=1_000_050)
    touch(unit / "sub" / "g", atime=1_000_010, mtime=1_000_050)
    (unit / "link").symlink_to(unit / "f")
    look(unit, now=NOW, reset=True)
    assert sorted((name, info.st_ino) for name, info in calls) == [
        ("f", (unit / "f").stat().st_ino),
        ("g", (unit / "sub" / "g").stat().st_ino),
    ]


def test_reset_rearms_a_file_unit_by_its_path(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(platform, "rearm_atime", lambda path, info: calls.append(path) or False)
    file = touch(tmp_path / "f", atime=1_000_060, mtime=1_000_050)
    assert not look(file, now=NOW, reset=False).unresettable
    assert calls == []
    assert look(file, now=NOW, reset=True).unresettable
    assert calls == [file]


def test_unresettable_file_marks_unit(tmp_path, monkeypatch):
    replace_rearm(monkeypatch, tmp_path, lambda name, info: False)
    unit = tmp_path / "unit"
    touch(unit / "f", atime=1_000_050, mtime=1_000_050)
    seen = look(unit, now=NOW, reset=True)
    assert seen.unresettable
    assert seen.last_used == 1_000_050


def test_other_reset_errors_propagate(tmp_path, monkeypatch):
    def fail(name, info):
        raise OSError(errno.EIO, "io")

    replace_rearm(monkeypatch, tmp_path, fail)
    touch(tmp_path / "unit" / "f", atime=1_000_050, mtime=1_000_050)
    with pytest.raises(OSError):
        look(tmp_path / "unit", now=NOW, reset=True)


def test_seen_is_frozen():
    seen = Seen(last_used=None, size=0, atime_tracked=True, unresettable=False)
    with pytest.raises(AttributeError):
        seen.size = 1  # type: ignore[misc]


# noatime ----------------------------------------------------------------------------------------


def test_look_reports_untracked_atime(tmp_path, monkeypatch):
    monkeypatch.setattr(platform, "atime_tracked", lambda path: False)
    unit = tmp_path / "unit"
    touch(unit / "f", atime=1_000_050, mtime=1_000_050)
    assert not look(unit, now=NOW, reset=False).atime_tracked


@contextmanager
def unlistable_and_newest(directory: Path, mode: int = 0):
    """`unlistable`, with a time of the directory that is newer than all others in it. Yield it."""
    if not WINDOWS:
        with unlistable(directory, mode):
            yield directory.lstat().st_ctime  # the chmod made this the newest time
        return
    before = directory.stat()
    later = int(time.time()) + 1000  # st_ctime is the creation time there, so set the mtime
    set_times(directory, (later, later))
    with unlistable(directory):
        yield later
    set_times(directory, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_unreadable_subdirectory_counts_by_its_own_times(tmp_path):
    unit = tmp_path / "unit"
    locked = unit / "locked"
    locked.mkdir(parents=True)
    (locked / "f").write_text("xyz")
    with unlistable_and_newest(locked) as stamp:
        seen = look(unit, now=stamp, reset=False)
    assert seen.last_used == stamp and seen.size == 0


def test_a_directory_that_another_process_keeps_to_itself_counts_by_its_own_times(
    tmp_path, monkeypatch
):
    unit = tmp_path / "unit"
    touch(unit / "sub" / "f", atime=1_000_090, mtime=1_000_090)
    os.utime(unit / "sub", (1_000_030, 1_000_030))

    def refused(self, name, seen):
        raise InUse(errno.EBUSY, "open elsewhere", name)

    monkeypatch.setattr(dir_type(tmp_path), "open", refused)
    seen = look(unit, now=NOW, reset=False)
    assert seen.last_used == 1_000_030 and seen.size == 0


def test_unreadable_subdirectory_after_readable_siblings_counts(tmp_path):
    unit = tmp_path / "unit"
    names = ["a", "b", "c"]
    for name in names:
        touch(unit / name / "sub" / "f", atime=1_000_030, mtime=1_000_030)
    for name in names:  # in some run, the locked one comes after a walked sibling
        with unlistable_and_newest(unit / name) as stamp:
            seen = look(unit, now=stamp, reset=False)
        assert seen.last_used == stamp and seen.size == len(names) - 1


class _Untyped:
    """A scandir entry on a file system without d_type: each type check stats the entry."""

    def __init__(self, name, dir_fd):
        self.name = name
        self.dir_fd = dir_fd

    def is_dir(self, *, follow_symlinks=True):
        info = os.stat(self.name, dir_fd=self.dir_fd, follow_symlinks=follow_symlinks)
        return stat.S_ISDIR(info.st_mode)

    def is_symlink(self):
        return stat.S_ISLNK(os.stat(self.name, dir_fd=self.dir_fd, follow_symlinks=False).st_mode)


class _Listing:
    def __init__(self, entries):
        self.entries = iter(entries)

    def __iter__(self):
        return self.entries

    def __enter__(self):
        return self.entries

    def __exit__(self, *exc):
        return False


@pytest.fixture(params=["d_type", "no d_type"])
def file_system(request, monkeypatch):
    """Run the test with and without d_type in the listings that fwalk reads by fd."""
    if request.param == "no d_type":
        real = os.scandir

        def untyped(path=None):
            if not isinstance(path, int):
                return real(path)
            with real(path) as entries:
                return _Listing([_Untyped(entry.name, path) for entry in entries])

        monkeypatch.setattr(os, "scandir", untyped)
    return request.param


@pytest.mark.posix
def test_subdirectory_without_search_permission_counts_by_its_own_times(
    tmp_path, file_system, capsys
):
    unit = tmp_path / "unit"
    touch(unit / "a", atime=1_000_030, mtime=1_000_030, text="12")
    hidden = unit / "hidden"
    later = time.time() + 1000
    touch(hidden / "f", atime=later, mtime=later, text="345")
    (hidden / "deeper").mkdir()
    hidden.chmod(0o444)
    try:
        stamp = hidden.lstat().st_ctime
        seen = look(unit, now=later + 10, reset=False)
    finally:
        hidden.chmod(0o755)
    assert seen.last_used == stamp and seen.size == 2
    assert "hidden cannot be searched, so its contents are skipped" in capsys.readouterr().err


@pytest.mark.parametrize(
    "mode", [0, *(pytest.param(m, marks=pytest.mark.posix) for m in (0o100, 0o200, 0o300, 0o444))]
)
def test_unreadable_unit_root_counts_by_its_own_times(tmp_path, mode, file_system, capsys):
    unit = tmp_path / "unit"
    unit.mkdir()
    (unit / "f").write_text("xyz")
    with unlistable_and_newest(unit, mode) as stamp:
        seen = look(unit, now=stamp, reset=False)
    assert seen == Seen(stamp, 0, True, False)
    assert "unit cannot be" in capsys.readouterr().err


@pytest.mark.posix
@pytest.mark.parametrize("reset", [False, True])
def test_file_unit_under_a_search_only_parent_is_counted(tmp_path, reset):
    parent = tmp_path / "parent"
    file = touch(parent / "f", atime=1_000_080, mtime=1_000_080, text="12")
    parent.chmod(0o100)
    try:
        seen = look(file, now=NOW, reset=reset)
    finally:
        parent.chmod(0o755)
    assert seen == Seen(1_000_080, 2, True, False)


@pytest.mark.posix
@pytest.mark.parametrize("reset", [False, True])
def test_unit_under_a_search_only_parent_is_walked(tmp_path, reset):
    parent = tmp_path / "parent"
    unit = parent / "unit"
    touch(unit / "sub" / "f", atime=1_000_030, mtime=1_000_080, text="12")
    os.utime(unit / "sub", (1_000_010, 1_000_010))
    os.utime(unit, (1_000_010, 1_000_010))
    parent.chmod(0o100)
    try:
        seen = look(unit, now=NOW, reset=reset)
    finally:
        parent.chmod(0o755)
    assert seen.last_used == 1_000_080 and seen.size == 2


def open_fds():
    return len(os.listdir("/dev/fd"))


def deep_chain(root: Path, depth: int) -> None:
    """Make root/d/d/... below it, with a file at the bottom."""
    bottom = long_path(root).joinpath(*["d"] * depth)
    bottom.mkdir(parents=True)
    (bottom / "f").write_text("xyz")


def frames() -> int:
    count, frame = 0, sys._getframe()
    while frame is not None:
        count, frame = count + 1, frame.f_back
    return count


def test_tree_deeper_than_the_recursion_limit_is_walked(tmp_path):
    unit = tmp_path / "unit"
    deep_chain(unit, 300)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(frames() + 60)
    try:
        seen = look(unit, now=time.time() + 10, reset=False)
    finally:
        sys.setrecursionlimit(limit)
    assert seen.size == 3


@pytest.mark.posix
def test_walk_avoids_os_fwalk(tmp_path, monkeypatch):
    """Older Python 3.12 releases implement fwalk with recursion. Newer ones do not."""

    def recursive(*args, **kwargs):
        raise AssertionError("os.fwalk is recursive on some supported Pythons")

    monkeypatch.setattr(os, "fwalk", recursive)
    touch(tmp_path / "unit" / "a" / "f", atime=1_000_030, mtime=1_000_030)
    assert look(tmp_path / "unit", now=NOW, reset=False).last_used == 1_000_030


@pytest.mark.posix
def test_deep_chain_holds_no_more_than_a_few_fds(tmp_path):
    unit = tmp_path / "unit"
    deep_chain(unit, 300)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    before = open_fds()
    resource.setrlimit(resource.RLIMIT_NOFILE, (before + 30, hard))
    try:
        seen = look(unit, now=time.time() + 10, reset=False)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert seen.size == 3
    assert open_fds() == before


@pytest.mark.posix
def test_every_fd_is_closed_on_each_path(tmp_path, file_system):
    unit = tmp_path / "unit"
    touch(unit / "a" / "b" / "f", atime=1_000_030, mtime=1_000_030)
    touch(unit / "c" / "f", atime=1_000_030, mtime=1_000_030)
    (unit / "locked").mkdir()
    (unit / "locked").chmod(0)
    (unit / "d" / "e").mkdir(parents=True)
    (unit / "d").chmod(0o444)
    before = open_fds()
    try:
        look(unit, now=time.time() + 10, reset=False)
    finally:
        (unit / "locked").chmod(0o755)
        (unit / "d").chmod(0o755)
    assert open_fds() == before


# last_used -----


def test_last_used_merges_looks():
    from housekeeping.evidence import last_used

    looks = [Seen(10.0, 1, True, False), Seen(None, 1, True, False), Seen(30.0, 1, True, False)]
    assert last_used(looks, now=100.0) == (30.0, True)
    assert last_used([], now=100.0) == (None, True)
    assert last_used([*looks, Seen(None, 0, True, True)], now=100.0) == (100.0, True)
    assert last_used([*looks, Seen(None, 0, False, False)], now=100.0) == (None, False)
