"""The POSIX Dir and the per-platform atime drivers."""

import errno
import fcntl
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import spy_on_sync

from housekeeping import platform
from housekeeping.platform import _linux, _macos, _posix

pytestmark = pytest.mark.posix


def chmod_calls(monkeypatch) -> list[object]:
    """Record every chmod and fchmod, then let it through."""
    calls: list[object] = []
    real_chmod, real_fchmod = os.chmod, os.fchmod

    def spy_chmod(path, mode, **kwargs):
        calls.append(path)
        return real_chmod(path, mode, **kwargs)

    def spy_fchmod(fd, mode):
        calls.append(fd)
        return real_fchmod(fd, mode)

    monkeypatch.setattr(os, "chmod", spy_chmod)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    monkeypatch.setattr(os, "supports_follow_symlinks", {*os.supports_follow_symlinks, spy_chmod})
    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, spy_chmod})
    return calls


@pytest.fixture
def locked(tmp_path):
    """A 0o500 directory that holds a file and a subdirectory."""
    path = tmp_path / "locked"
    (path / "sub").mkdir(parents=True)
    (path / "f").write_text("x")
    path.chmod(0o500)
    yield path
    path.chmod(0o700)


# Dir.open =====


def open_checked(via, parent, name, seen):
    """Dir.open, or open_dir with `seen` on the same path."""
    if via == "Dir.open":
        return parent.open(name, seen)
    return platform.open_dir(parent.path / name, grantable=False, seen=seen)


@pytest.mark.parametrize("via", ["Dir.open", "open_dir"])
@pytest.mark.parametrize("replacement", ["directory", "symlink", "file"])
def test_open_returns_none_for_swapped_dir(tmp_path, replacement, via):
    (tmp_path / "sub").mkdir()
    with platform.open_dir(tmp_path, grantable=False) as parent:
        seen = parent.lstat("sub")
        (tmp_path / "sub").rename(tmp_path / "moved")
        if replacement == "directory":
            (tmp_path / "sub").mkdir()
        elif replacement == "symlink":
            (tmp_path / "sub").symlink_to(tmp_path / "moved")
        else:
            (tmp_path / "sub").write_text("x")
        assert open_checked(via, parent, "sub", seen) is None


@pytest.mark.parametrize("via", ["Dir.open", "open_dir"])
def test_open_raises_for_vanished(tmp_path, via):
    (tmp_path / "sub").mkdir()
    with platform.open_dir(tmp_path, grantable=False) as parent:
        seen = parent.lstat("sub")
        (tmp_path / "sub").rmdir()
        with pytest.raises(FileNotFoundError):
            open_checked(via, parent, "sub", seen)


def test_open_gives_the_child_by_path(tmp_path):
    (tmp_path / "sub" / "deeper").mkdir(parents=True)
    with platform.open_dir(tmp_path, grantable=False) as parent:
        child = parent.open("sub", parent.lstat("sub"))
        assert child is not None
        with child:
            assert child.path == tmp_path / "sub"
            assert child.names() == ["deeper"]
            assert child.stat().st_ino == (tmp_path / "sub").stat().st_ino


@pytest.mark.parametrize("via", ["open_dir", "Dir.open"])
def test_sync_reaches_the_disk_with_the_directory_itself(tmp_path, monkeypatch, via):
    (tmp_path / "sub").mkdir()
    synced = []
    spy_on_sync(monkeypatch, synced.append)
    before = len(os.listdir("/dev/fd"))
    with platform.open_dir(tmp_path, grantable=False) as top:
        if via == "open_dir":
            top.sync()
        else:
            with top.open("sub", top.lstat("sub")) as child:
                child.sync()
    assert synced == [(tmp_path if via == "open_dir" else tmp_path / "sub").stat().st_ino]
    assert len(os.listdir("/dev/fd")) == before


def sync_both_ways(path: Path) -> None:
    with (path / "f").open("w") as file:
        platform.sync_file(file.fileno())
    with platform.open_dir(path, grantable=False) as directory:
        directory.sync()


def full_sync_answers(monkeypatch, code: int) -> list[str]:
    """F_FULLFSYNC fails with `code`. Return the record of the calls."""
    calls: list[str] = []
    fsync = os.fsync

    def refuse(fd, command, *args):
        assert command == fcntl.F_FULLFSYNC
        calls.append("full")
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "fcntl", refuse)
    monkeypatch.setattr(os, "fsync", lambda fd: (fsync(fd), calls.append("fsync")))
    return calls


@pytest.mark.macos
@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL])
def test_macos_sync_falls_back_to_fsync_where_the_file_system_refuses_a_full_one(
    tmp_path, monkeypatch, code
):
    calls = full_sync_answers(monkeypatch, code)
    sync_both_ways(tmp_path)
    assert calls == ["full", "fsync"] * 2


@pytest.mark.macos
def test_macos_sync_that_fails_is_an_error(tmp_path, monkeypatch):
    calls = full_sync_answers(monkeypatch, errno.EIO)
    with pytest.raises(OSError, match=os.strerror(errno.EIO)), (tmp_path / "f").open("w") as file:
        platform.sync_file(file.fileno())
    assert calls == ["full"]


# Links =====

IS_LINK = {"dir": False, "to-dir": True, "dangling": True}


@pytest.fixture
def links(tmp_path):
    """A directory that holds a directory, a symlink to it and a dangling symlink."""
    path = tmp_path / "links"
    (path / "dir").mkdir(parents=True)
    (path / "to-dir").symlink_to(path / "dir")
    (path / "dangling").symlink_to(path / "missing")
    return path


def test_is_link(links):
    assert {name: platform.is_link(links / name) for name in IS_LINK} == IS_LINK


def test_lstat_by_path_and_by_dir_fd(links):
    assert {name: stat.S_ISLNK(platform.lstat(links / name).st_mode) for name in IS_LINK} == IS_LINK
    fd = os.open(links, os.O_RDONLY | os.O_DIRECTORY)
    try:
        by_fd = {name: stat.S_ISLNK(platform.lstat(name, dir_fd=fd).st_mode) for name in IS_LINK}
    finally:
        os.close(fd)
    assert by_fd == IS_LINK


def test_dir_lstat(links):
    with platform.open_dir(links, grantable=False) as top:
        assert {name: stat.S_ISLNK(top.lstat(name).st_mode) for name in IS_LINK} == IS_LINK


def test_scandir_entries_report_links_without_following(links):
    with platform.scandir(links) as scan:
        entries = {entry.name: entry for entry in scan}
    assert entries.keys() == IS_LINK.keys()
    assert {name: entries[name].is_symlink() for name in IS_LINK} == IS_LINK
    modes = {name: entries[name].stat(follow_symlinks=False).st_mode for name in IS_LINK}
    assert {name: stat.S_ISLNK(mode) for name, mode in modes.items()} == IS_LINK
    dirs = {name: entries[name].is_dir(follow_symlinks=False) for name in IS_LINK}
    assert dirs == {"dir": True, "to-dir": False, "dangling": False}


# Grants =====


def test_unlink_grants_grantable_parent_once(locked, monkeypatch):
    grants = []
    real = _posix._fgrant
    monkeypatch.setattr(_posix, "_fgrant", lambda fd: grants.append(fd) or real(fd))
    with platform.open_dir(locked, grantable=True) as parent:
        parent.unlink("f")
        parent.rmdir("sub")
    assert len(grants) == 1
    assert stat.S_IMODE(locked.stat().st_mode) == 0o700
    assert list(locked.iterdir()) == []


def test_non_grantable_dir_is_never_chmodded(locked, monkeypatch):
    calls = chmod_calls(monkeypatch)
    with platform.open_dir(locked, grantable=False) as parent:
        with pytest.raises(PermissionError):
            parent.unlink("f")
        with pytest.raises(PermissionError):
            parent.rmdir("sub")
        parent.grant()
    assert calls == []
    assert stat.S_IMODE(locked.stat().st_mode) == 0o500


def test_grant_by_name_reaches_an_entry_of_a_non_grantable_dir(tmp_path):
    (tmp_path / "sub").mkdir(mode=0o000)
    with platform.open_dir(tmp_path, grantable=False) as parent:
        parent.grant("sub")
    assert stat.S_IMODE((tmp_path / "sub").stat().st_mode) == 0o700


def test_failed_grant_never_reads_as_a_vanished_entry(locked, monkeypatch):
    def vanished(fd):
        raise FileNotFoundError(errno.ENOENT, "no such file", f"/proc/self/fd/{fd}")

    monkeypatch.setattr(_posix, "_fgrant", vanished)
    with platform.open_dir(locked, grantable=True) as parent, pytest.raises(OSError) as raised:
        parent.unlink("f")
    assert not isinstance(raised.value, FileNotFoundError)
    assert raised.value.errno == errno.ENOENT


def test_chmod_by_name_without_lchmod_skips_symlinks_and_fails_closed(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir(mode=0o500)
    (tmp_path / "link").symlink_to(target)
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked").chmod(0o000)
    monkeypatch.setattr(os, "supports_follow_symlinks", set())
    monkeypatch.delattr(os, "O_PATH", raising=False)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        _posix._grant_by_name(fd, "link")
        with pytest.raises(PermissionError):
            _posix._grant_by_name(fd, "locked")
        assert stat.S_IMODE(target.stat().st_mode) == 0o500
        assert stat.S_IMODE((tmp_path / "locked").stat().st_mode) == 0o000
    finally:
        os.close(fd)
        (tmp_path / "locked").chmod(0o700)
        target.chmod(0o700)


def test_chmod_by_path_without_lchmod_skips_a_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir(mode=0o500)
    (tmp_path / "link").symlink_to(target)
    monkeypatch.setattr(os, "supports_follow_symlinks", set())
    _posix._chmod_nofollow(tmp_path / "link", 0o777)
    assert stat.S_IMODE(target.stat().st_mode) == 0o500


# Moves =====


def test_move_within_one_directory_never_changes_a_mode(locked, monkeypatch):
    sub = locked / "sub"
    sub.chmod(0o555)
    calls = chmod_calls(monkeypatch)
    with pytest.raises(PermissionError):
        platform.move(sub, locked / "other")
    assert calls == []
    monkeypatch.undo()
    locked.chmod(0o700)
    platform.move(sub, locked / "other")
    assert stat.S_IMODE((locked / "other").stat().st_mode) == 0o555


def test_move_keeps_the_mode_of_a_readonly_directory(locked, tmp_path):
    (tmp_path / "other").mkdir()
    moved = tmp_path / "other" / "moved"
    platform.move(locked, moved)
    assert not locked.exists() and (moved / "f").read_text() == "x"
    assert stat.S_IMODE(moved.stat().st_mode) == 0o500
    platform.move_back(moved, locked)  # the fixture restores the mode at this path


@pytest.mark.parametrize("renamed", [True, False])
def test_a_mode_that_cannot_be_restored_is_a_warning(
    locked, tmp_path, monkeypatch, capsys, renamed
):
    (tmp_path / "other").mkdir()
    moved, real = tmp_path / "other" / "moved", os.chmod

    def chmod(path, mode, **kwargs):
        if mode == 0o500:
            raise PermissionError(errno.EPERM, "no restore")
        return real(path, mode, **kwargs)

    def rename(src, dst):
        raise PermissionError(errno.EACCES, "no rename")

    if real in os.supports_follow_symlinks:
        monkeypatch.setattr(os, "supports_follow_symlinks", {chmod})
        monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, chmod})
    monkeypatch.setattr(os, "chmod", chmod)
    if renamed:
        platform.move(locked, moved)
    else:
        monkeypatch.setattr(os, "rename", rename)
        with pytest.raises(PermissionError, match="no rename"):
            platform.move(locked, moved)
    monkeypatch.undo()
    [line] = capsys.readouterr().err.splitlines()
    assert line.startswith("WARNING: ") and "0o500" in line and "no restore" in line
    assert str(moved if renamed else locked) in line
    if renamed:
        os.rename(moved, locked)  # where the fixture looks for it


@pytest.mark.parametrize("kind", ["file", "symlink"])
@pytest.mark.parametrize("recreated", ["file", "symlink", "directory"])
def test_move_back_never_replaces(tmp_path, kind, recreated):
    src, dst = tmp_path / "src", tmp_path / "dst"

    def make(path, what, text):
        if what == "file":
            path.write_text(text)
        elif what == "symlink":
            path.symlink_to(text)
        else:
            path.mkdir()

    make(src, kind, "old")
    make(dst, recreated, "new")
    before = os.lstat(dst).st_ino
    with pytest.raises(FileExistsError):
        platform.move_back(src, dst)
    assert os.lstat(dst).st_ino == before and os.path.lexists(src)


def test_move_back_of_a_directory_keeps_a_recreated_file_and_a_filled_directory(tmp_path):
    src = tmp_path / "src"
    (src / "old").mkdir(parents=True)
    (tmp_path / "file").write_text("new")
    (tmp_path / "filled" / "new").mkdir(parents=True)
    for name in ("file", "filled"):
        with pytest.raises(OSError):
            platform.move_back(src, tmp_path / name)
    assert (tmp_path / "file").read_text() == "new"
    assert (tmp_path / "filled" / "new").exists() and (src / "old").exists()


@pytest.mark.parametrize("kind", ["file", "symlink", "directory"])
def test_move_back_restores(tmp_path, kind):
    src, dst = tmp_path / "src", tmp_path / "dst"
    if kind == "file":
        src.write_text("x")
    elif kind == "symlink":
        src.symlink_to("missing")
    else:
        src.mkdir()
    before = os.lstat(src)
    platform.move_back(src, dst)
    after = os.lstat(dst)
    assert (after.st_ino, after.st_mode, after.st_nlink) == (
        before.st_ino, before.st_mode, before.st_nlink,
    )  # fmt: skip
    assert not os.path.lexists(src)


# atime =====


def touch(path: Path, *, atime: float, mtime: float) -> Path:
    path.write_text("x")
    os.utime(path, (atime, mtime))
    return path


def times(*, atime_ns: int, mtime_ns: int) -> SimpleNamespace:
    return SimpleNamespace(st_atime_ns=atime_ns, st_mtime_ns=mtime_ns)


def test_macos_rearm_rule_targets_one_second_before_mtime():
    set_to = []
    info = times(atime_ns=1_000_060_000_000_000, mtime_ns=1_000_050_000_000_007)
    assert _macos._rearm(info, set_to.append)
    assert set_to == [1_000_049_000_000_007]


def test_macos_rearm_rule_targets_the_epoch_for_a_subsecond_mtime():
    set_to = []
    assert _macos._rearm(times(atime_ns=500_000_000, mtime_ns=500_000_000), set_to.append)
    assert set_to == [0]


def test_macos_rearm_rule_skips_an_atime_below_the_mtime():
    set_to = []
    info = times(atime_ns=1_000_010_000_000_000, mtime_ns=1_000_050_000_000_000)
    assert _macos._rearm(info, set_to.append)
    assert set_to == []


@pytest.mark.parametrize("mtime_ns", [0, -1_000_000_000])
def test_macos_rearm_rule_is_false_for_an_mtime_at_or_before_the_epoch(mtime_ns):
    set_to = []
    assert not _macos._rearm(times(atime_ns=mtime_ns, mtime_ns=mtime_ns), set_to.append)
    assert set_to == []


@pytest.mark.parametrize("code", [errno.EPERM, errno.EACCES, errno.EROFS])
def test_macos_rearm_rule_is_false_when_refused(code):
    def refuse(atime_ns):
        raise OSError(code, os.strerror(code))

    assert not _macos._rearm(times(atime_ns=1_000_000_000_000, mtime_ns=1_000_000_000_000), refuse)


def test_macos_rearm_rule_lets_other_errors_through():
    def fail(atime_ns):
        raise OSError(errno.EIO, "io")

    with pytest.raises(OSError) as raised:
        _macos._rearm(times(atime_ns=1_000_000_000_000, mtime_ns=1_000_000_000_000), fail)
    assert raised.value.errno == errno.EIO


@pytest.mark.macos
def test_rearm_atime_lowers_atime_on_macos_only(tmp_path):
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    low = touch(tmp_path / "low", atime=1_000_010, mtime=1_000_050)
    before = os.lstat(file)
    with platform.open_dir(tmp_path, grantable=False) as parent:
        assert parent.rearm_atime("f", parent.lstat("f"))
        assert parent.rearm_atime("low", parent.lstat("low"))
    after = os.lstat(file)
    assert after.st_atime_ns == before.st_mtime_ns - 1_000_000_000
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)
    assert os.lstat(low).st_atime_ns == 1_000_010 * 1_000_000_000


@pytest.mark.macos
@pytest.mark.parametrize("code", [errno.EPERM, errno.EACCES, errno.EROFS])
def test_rearm_atime_that_is_refused_is_false(tmp_path, monkeypatch, code):
    def refuse(path, ns, dir_fd=None):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(_macos, "set_atime", refuse)
    touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    with platform.open_dir(tmp_path, grantable=False) as parent:
        assert not parent.rearm_atime("f", parent.lstat("f"))


@pytest.mark.macos
def test_rearm_atime_lets_other_errors_through(tmp_path, monkeypatch):
    def fail(path, ns, dir_fd=None):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(_macos, "set_atime", fail)
    touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    with platform.open_dir(tmp_path, grantable=False) as parent, pytest.raises(OSError):
        parent.rearm_atime("f", parent.lstat("f"))


@pytest.mark.macos
def test_rearm_atime_of_mtime_at_epoch_is_false(tmp_path):
    file = tmp_path / "f"
    file.write_text("x")
    os.utime(file, ns=(0, 0))
    with platform.open_dir(tmp_path, grantable=False) as parent:
        assert not parent.rearm_atime("f", parent.lstat("f"))


@pytest.mark.macos
def test_set_atime_relative_to_dir_fd(tmp_path):
    touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    fd = os.open(tmp_path, os.O_RDONLY)
    try:
        _macos.set_atime("f", 1_000_010 * 1_000_000_000, dir_fd=fd)
    finally:
        os.close(fd)
    assert os.lstat(tmp_path / "f").st_atime_ns == 1_000_010 * 1_000_000_000


@pytest.mark.macos
def test_set_atime_leaves_mtime_and_ctime(tmp_path):
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    _macos.set_atime(file, 1_000_010 * 1_000_000_000 + 7)
    after = os.lstat(file)
    assert after.st_atime_ns == 1_000_010 * 1_000_000_000 + 7
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)


@pytest.mark.linux
def test_rearm_atime_on_linux_leaves_the_file(tmp_path):
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    with platform.open_dir(tmp_path, grantable=False) as parent:
        assert parent.rearm_atime("f", parent.lstat("f"))
    assert platform.rearm_atime(file, os.lstat(file))
    assert os.lstat(file).st_atime_ns == before.st_atime_ns


@pytest.mark.macos
def test_rearm_atime_by_path_lowers_atime(tmp_path):
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    before = os.lstat(file)
    assert platform.rearm_atime(file, before)
    after = os.lstat(file)
    assert after.st_atime_ns == before.st_mtime_ns - 1_000_000_000
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)


@pytest.mark.macos
@pytest.mark.parametrize("code", [errno.EPERM, errno.EACCES, errno.EROFS])
def test_rearm_atime_by_path_that_is_refused_is_false(tmp_path, monkeypatch, code):
    def refuse(path, ns, dir_fd=None):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(_macos, "set_atime", refuse)
    file = touch(tmp_path / "f", atime=1_000_050, mtime=1_000_050)
    assert not platform.rearm_atime(file, os.lstat(file))


def test_noatime_detected(monkeypatch, tmp_path):
    monkeypatch.setattr(_macos, "_statfs_flags", lambda path: _macos.MNT_NOATIME | 1)
    assert not _macos.atime_tracked(tmp_path)
    monkeypatch.setattr(_macos, "_statfs_flags", lambda path: 0x4000)
    assert _macos.atime_tracked(tmp_path)
    monkeypatch.setattr(os, "ST_NOATIME", 1024, raising=False)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=1024 | 1))
    assert not _linux.atime_tracked(tmp_path)
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=1))
    assert _linux.atime_tracked(tmp_path)


@pytest.mark.macos
def test_statfs_layout_is_sane(tmp_path):
    flags = _macos._statfs_flags(tmp_path)
    assert flags & 0x1000  # MNT_LOCAL: the temp dir is on a local volume
    assert _macos.atime_tracked(tmp_path)


@pytest.mark.linux
def test_atime_tracked_runs_on_linux(tmp_path):
    assert _linux.atime_tracked(tmp_path) is True


def test_macos_read_quietly_sets_no_atime_back_on_a_fifo(tmp_path, capsys):
    """A FIFO is never read, so its atime is left to whatever else changes it, and nothing is logged."""
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    os.utime(fifo, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    with _macos.read_quietly(fifo):
        os.utime(fifo, ns=(2_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    assert os.stat(fifo).st_atime_ns == 2_000_000_000_000_000_000
    assert capsys.readouterr().err == ""
