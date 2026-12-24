import errno
import hashlib
import os
import shutil
import stat
import threading
from pathlib import Path

import pytest
from conftest import (
    WINDOWS,
    before,
    deny_unlink,
    dir_type,
    long_path,
    refuse,
    spy_on_sync,
    unlistable,
)

from housekeeping import platform, sibling_dirs, trash
from housekeeping.config import Config, state_dir
from housekeeping.platform import InUse
from housekeeping.trash import Leftover, MountInTrash, MountInUnit, Vanished, purge, remove
from housekeeping.units import Group

HEX16 = "0123456789abcdef"
REAL_CHMOD = os.chmod  # tests patch os.chmod, and the cleanup must not see that


def make_config(*dirs: Path) -> Config:
    return Config(trash_dirs=tuple(dirs), log_path=None, log_count=5, log_age=None, log_size=None)


def make_tree(root: Path) -> Path:
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "file").write_text("x")
    (root / "top").write_text("y")
    return root


def siblings(parent: Path) -> list[Path]:
    return sorted(parent.glob(".housekeeping-trash-*"))


def records() -> list[Path]:
    directory = state_dir() / "sibling-dirs"
    return sorted(directory.iterdir()) if directory.exists() else []


def left(via: str, unit: Path, base: Path) -> list[Path]:
    """The moved entries of the unit that still exist."""
    return entries(base) if via == "trash" else siblings(unit.parent)


def entries(base: Path) -> list[Path]:
    return sorted((base / ".housekeeping-trash").iterdir())


def mounts(monkeypatch, *paths: Path) -> None:
    monkeypatch.setattr(platform, "mount_points", lambda: list(paths))


def with_device(result: os.stat_result, delta: int = 1) -> os.stat_result:
    kind, (values, extra) = result.__reduce__()  # `extra`: also what only one platform has
    return kind((*values[:2], result.st_dev + delta, *values[3:]), extra)


def other_device(monkeypatch, *roots: Path) -> None:
    """Make os.stat report a different st_dev for every path at or under the roots."""
    real = os.stat

    def fake(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        if any(Path(path).is_relative_to(root) for root in roots):
            return with_device(result)
        return result

    monkeypatch.setattr(os, "stat", fake)


@pytest.fixture(autouse=True)
def no_real_mounts(monkeypatch):
    mounts(monkeypatch)


@pytest.fixture(autouse=True)
def restore_modes(tmp_path):
    """Give the owner full access to every directory, so that pytest can clean up."""
    yield
    todo = [tmp_path]
    while todo:
        path = todo.pop()
        try:
            if path.is_symlink() or not path.is_dir():
                continue
            REAL_CHMOD(path, 0o700)
            todo.extend(path.iterdir())
        except OSError:
            continue  # out of reach by path, for example a tree deeper than PATH_MAX


@pytest.fixture
def unit(tmp_path):
    return make_tree(tmp_path / "cache" / "unit")


@pytest.fixture
def base(tmp_path):
    return tmp_path / "trash"


# Rename and delete =====


def test_unit_renamed_into_trash_then_removed(unit, base, monkeypatch):
    seen = []
    real = trash._delete

    def spy(path, **kwargs):
        seen.append((path, (path / "a" / "b" / "file").exists(), unit.exists()))
        return real(path, **kwargs)

    monkeypatch.setattr(trash, "_delete", spy)
    assert remove(unit, make_config(base)).removed == (0,)
    assert not unit.exists()
    [(path, complete, unit_existed)] = seen
    assert path.parent == base / ".housekeeping-trash"
    assert len(path.name) == 16 and set(path.name) <= set(HEX16)
    assert complete and not unit_existed
    assert entries(base) == []


def test_tool_never_sees_partial_unit(unit, base, monkeypatch):
    monkeypatch.setattr(trash, "_delete", lambda *args, **kwargs: None)
    assert remove(unit, make_config(base)).removed == (0,)
    assert not unit.exists()
    [entry] = entries(base)
    assert (entry / "a" / "b" / "file").read_text() == "x"
    assert (entry / "top").read_text() == "y"


def test_first_trash_dir_on_same_device(unit, tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    remove(unit, make_config(first, second))
    assert (first / ".housekeeping-trash").is_dir()
    assert not second.exists()


def test_first_trash_dir_on_other_device_is_skipped(unit, tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    other_device(monkeypatch, first)
    seen = []
    monkeypatch.setattr(trash, "_delete", lambda path, **kwargs: seen.append(path))
    remove(unit, make_config(first, second))
    assert not (first / ".housekeeping-trash").exists()
    assert [path.parent for path in seen] == [second / ".housekeeping-trash"]


def test_missing_trash_dir_created(unit, tmp_path):
    base = tmp_path / "new" / "deeper" / "trash"
    assert remove(unit, make_config(base)).removed == (0,)
    assert (base / ".housekeeping-trash").is_dir()


@pytest.mark.posix
def test_a_new_trash_dir_is_for_its_owner_only(unit, base):
    remove(unit, make_config(base))
    assert stat.S_IMODE((base / ".housekeeping-trash").stat().st_mode) == 0o700


def test_missing_trash_dir_counts_by_its_nearest_existing_parent(unit, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    first, second = other / "missing" / "trash", tmp_path / "second"
    other_device(monkeypatch, other)
    remove(unit, make_config(first, second))
    assert not (other / "missing").exists()
    assert (second / ".housekeeping-trash").is_dir()


@pytest.mark.posix
@pytest.mark.parametrize("readonly", ["base", "subdir"])
def test_unwritable_trash_dir_skipped(unit, tmp_path, readonly, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    locked = first
    if readonly == "subdir":
        locked = first / ".housekeeping-trash"
        locked.mkdir()
    locked.chmod(0o555)
    try:
        assert remove(unit, make_config(first, second)).removed == (0,)
    finally:
        locked.chmod(0o755)
    assert (second / ".housekeeping-trash").is_dir()
    assert str(first) in capsys.readouterr().err


def test_no_trash_dir_deletes_in_place(unit, base, monkeypatch, capsys):
    base.mkdir()
    other_device(monkeypatch, base)
    assert remove(unit, make_config(base)).removed == (0,)
    assert not unit.exists()
    assert not (base / ".housekeeping-trash").exists()
    assert "deleted in place: no trash dir on " in capsys.readouterr().err


def test_no_trash_dir_with_in_place_false_keeps_unit(unit, base, monkeypatch):
    base.mkdir()
    other_device(monkeypatch, base)
    assert remove(unit, make_config(base), in_place=False).kept
    assert (unit / "a" / "b" / "file").read_text() == "x"
    assert not (base / ".housekeeping-trash").exists()


def test_no_trash_dirs_at_all(unit):
    assert remove(unit, make_config(), in_place=False).kept
    assert unit.exists()
    assert remove(unit, make_config()).removed == (0,)
    assert not unit.exists()


@pytest.mark.parametrize("mode", [0o555, 0o000, 0o200])
@pytest.mark.parametrize("via", ["trash", "in place"])
def test_readonly_dirs_removed(unit, base, mode, via):
    (unit / "a" / "b" / "file").chmod(0o000)
    (unit / "a" / "b").chmod(mode)
    (unit / "a").chmod(mode)
    config = make_config(base) if via == "trash" else make_config()
    assert remove(unit, config).removed == (0,)
    assert not unit.exists()
    if via == "trash":
        assert entries(base) == []


def test_readonly_unit_renamed(unit, base):
    unit.chmod(0o555)
    assert remove(unit, make_config(base)).removed == (0,)
    assert not unit.exists()
    assert entries(base) == []


@pytest.mark.posix
def test_readonly_unit_gets_write_access_before_the_second_rename(unit, base, monkeypatch):
    unit.chmod(0o555)
    modes = []
    real = os.rename

    def fake(src, dst):
        modes.append(stat.S_IMODE(os.lstat(src).st_mode))
        if len(modes) == 1:
            raise PermissionError(errno.EACCES, "denied", str(src))
        return real(src, dst)

    monkeypatch.setattr(os, "rename", fake)
    assert remove(unit, make_config(base)).removed == (0,)
    assert modes == [0o555, 0o755]


@pytest.mark.posix
def test_failed_second_rename_restores_mode(unit, base, monkeypatch):
    unit.chmod(0o555)
    calls = []

    def deny(src, dst):
        calls.append(src)
        raise PermissionError(errno.EACCES, "denied", str(src))

    monkeypatch.setattr(os, "rename", deny)
    try:
        with pytest.raises(PermissionError):
            remove(unit, make_config(base))
        assert len(calls) == 2
        assert stat.S_IMODE(unit.stat().st_mode) == 0o555
    finally:
        unit.chmod(0o755)


def test_exdev_tries_next_trash_dir(unit, tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    real = platform.move

    def fake(src, dst):
        if Path(dst).is_relative_to(first):
            raise OSError(errno.EXDEV, "cross-device", str(dst))
        return real(src, dst)

    monkeypatch.setattr(platform, "move", fake)
    monkeypatch.setattr(trash, "_delete", lambda *args, **kwargs: None)
    assert remove(unit, make_config(first, second)).removed == (0,)
    assert not unit.exists()
    assert len(entries(second)) == 1
    assert entries(first) == []


def test_exdev_everywhere_means_no_trash_dir(unit, base, monkeypatch):
    real = platform.move

    def fake(src, dst):
        if Path(dst).is_relative_to(base):
            raise OSError(errno.EXDEV, "cross-device", str(dst))
        return real(src, dst)

    monkeypatch.setattr(platform, "move", fake)
    assert remove(unit, make_config(base), in_place=False).kept
    assert unit.exists()
    assert remove(unit, make_config(base)).removed == (0,)
    assert not unit.exists()


def test_trash_dir_inside_unit_refused(unit, tmp_path):
    inside, outside = unit / "trash", tmp_path / "outside"
    assert remove(unit, make_config(inside), in_place=False).kept
    assert not (inside / ".housekeeping-trash").exists()
    assert remove(unit, make_config(inside, outside)).removed == (0,)
    assert not unit.exists()
    assert (outside / ".housekeeping-trash").is_dir()


def test_trash_dir_inside_unit_via_symlink_refused(unit, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(unit)
    assert remove(unit, make_config(link / "trash"), in_place=False).kept
    assert not (unit / "trash").exists()


# Symlinks =====


def test_symlink_unit_keeps_target(tmp_path, base):
    target = make_tree(tmp_path / "target")
    link = tmp_path / "cache" / "link"
    link.parent.mkdir()
    link.symlink_to(target)
    assert remove(link, make_config(base)).removed == (0,)
    assert not link.is_symlink()
    assert (target / "a" / "b" / "file").read_text() == "x"


def test_symlink_unit_in_place_keeps_target(tmp_path):
    target = make_tree(tmp_path / "target")
    link = tmp_path / "link"
    link.symlink_to(target)
    assert remove(link, make_config()).removed == (0,)
    assert not link.is_symlink()
    assert (target / "a" / "b" / "file").read_text() == "x"


@pytest.mark.posix
def test_symlink_never_chmodded(tmp_path, base, monkeypatch):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "f").write_text("keep")
    secret = tmp_path / "secret"
    secret.write_text("keep")
    secret.chmod(0o000)
    outside.chmod(0o500)
    unit = make_tree(tmp_path / "cache" / "unit")
    (unit / "a" / "dir-link").symlink_to(outside)
    (unit / "a" / "file-link").symlink_to(secret)
    (unit / "a" / "broken-link").symlink_to(tmp_path / "missing")
    (unit / "a").chmod(0o555)
    (unit / "locked").mkdir()
    (unit / "locked" / "link").symlink_to(outside)
    (unit / "locked").chmod(0o000)
    chmodded = []
    real = os.chmod

    def spy(path, mode, *, dir_fd=None, follow_symlinks=True):
        chmodded.append(os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks))
        return real(path, mode, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def spy_fchmod(fd, mode, _real=os.fchmod):
        chmodded.append(os.fstat(fd))
        return _real(fd, mode)

    monkeypatch.setattr(os, "chmod", spy)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    try:
        assert remove(unit, make_config(base)).removed == (0,)
        kept = {outside.stat().st_ino, secret.stat().st_ino}
        assert len(chmodded) >= 2
        assert not any(stat.S_ISLNK(info.st_mode) or info.st_ino in kept for info in chmodded)
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
        assert stat.S_IMODE(secret.lstat().st_mode) == 0o000
        assert (outside / "inner" / "f").read_text() == "keep"
    finally:
        outside.chmod(0o755)
        secret.chmod(0o644)


# Mounts =====


@pytest.mark.parametrize("where", ["unit", "inside", "via symlinked parent"])
def test_mount_at_or_inside_unit_is_error_before_rename(unit, tmp_path, base, monkeypatch, where):
    mount = unit / "a" / "b" if where == "inside" else unit
    mounts(monkeypatch, tmp_path, mount)
    given = unit
    if where == "via symlinked parent":
        (tmp_path / "alias").symlink_to(unit.parent)
        given = tmp_path / "alias" / "unit"

    def forbidden(*args, **kwargs):
        raise AssertionError("must not rename or delete")

    monkeypatch.setattr(platform, "move", forbidden)
    monkeypatch.setattr(trash, "_delete", forbidden)
    with pytest.raises(MountInUnit):
        remove(given, make_config(base))
    assert (unit / "a" / "b" / "file").exists()
    assert not base.exists()


@pytest.mark.macos
def test_mount_under_a_unit_spelled_in_another_case_is_found(tmp_path, base, monkeypatch):
    unit = make_tree(tmp_path / "CaseUnit")
    mounts(monkeypatch, tmp_path, unit.resolve() / "a")
    assert (tmp_path / "caseunit").exists()  # the volume ignores case
    with pytest.raises(MountInUnit):
        remove(tmp_path / "caseunit", make_config(base))
    assert (unit / "a" / "b" / "file").exists()


def test_mount_at_symlink_target_is_not_in_the_unit(tmp_path, base, monkeypatch):
    target = make_tree(tmp_path / "target")
    link = tmp_path / "link"
    link.symlink_to(target)
    mounts(monkeypatch, tmp_path, target)
    assert remove(link, make_config(base)).removed == (0,)
    assert not link.is_symlink()
    assert target.exists()


def fake_mount_named_mnt(monkeypatch):
    real = os.lstat

    def fake(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        return with_device(result) if os.path.basename(path) == "mnt" else result

    monkeypatch.setattr(os, "lstat", fake)


def make_mnt_unit(tmp_path):
    unit = tmp_path / "cache" / "unit"
    (unit / "mnt").mkdir(parents=True)
    (unit / "mnt" / "file").write_text("x")
    return unit


def test_mount_appearing_inside_trash_entry_stops_delete(tmp_path, base, monkeypatch):
    unit = make_mnt_unit(tmp_path)
    fake_mount_named_mnt(monkeypatch)
    with pytest.raises(MountInTrash) as raised:
        remove(unit, make_config(base))
    assert isinstance(raised.value, Leftover)
    assert not unit.exists()
    [entry] = entries(base)
    assert (entry / "mnt" / "file").exists()
    monkeypatch.undo()
    mounts(monkeypatch, entry / "mnt")
    assert len(purge(make_config(base))) == 1


def test_mount_appearing_inside_unit_in_place_stops_delete(tmp_path, monkeypatch):
    unit = make_mnt_unit(tmp_path)
    fake_mount_named_mnt(monkeypatch)
    with pytest.raises(MountInTrash):
        remove(unit, make_config())
    [sibling] = siblings(unit.parent)
    assert (sibling / "mnt" / "file").exists()


def test_purge_runs_mount_check(base, monkeypatch):
    entry = base / ".housekeeping-trash" / HEX16
    (entry / "inner").mkdir(parents=True)
    mounts(monkeypatch, entry / "inner")
    errors = purge(make_config(base))
    assert len(errors) == 1 and str(entry) in errors[0]
    assert (entry / "inner").exists()


# Failures and no-ops =====


def test_vanished_unit_changes_nothing(tmp_path, base):
    with pytest.raises(Vanished):
        remove(tmp_path / "nothing", make_config(base))
    assert not base.exists()


def test_unit_vanishing_during_rename_is_vanished(unit, base, monkeypatch):
    def vanish(src, dst):
        shutil.rmtree(src)
        raise FileNotFoundError(errno.ENOENT, "gone", str(src))

    monkeypatch.setattr(platform, "move", vanish)
    with pytest.raises(Vanished):
        remove(unit, make_config(base))


def test_failed_rename_with_the_unit_still_there_is_an_error(unit, base, monkeypatch):
    def broken(src, dst):
        raise FileNotFoundError(errno.ENOENT, "no such directory", str(dst))

    monkeypatch.setattr(platform, "move", broken)
    with pytest.raises(FileNotFoundError) as raised:
        remove(unit, make_config(base))
    assert not isinstance(raised.value, Vanished)
    assert unit.exists()


def test_undeletable_file_raises_leftover_and_purge_retries(unit, base, monkeypatch):
    with monkeypatch.context() as patch:
        deny_unlink(patch, unit, "file")
        with pytest.raises(Leftover):
            remove(unit, make_config(base))
        assert not unit.exists()
        [entry] = entries(base)
        assert (entry / "a" / "b" / "file").exists()
        assert len(purge(make_config(base))) == 1
    assert purge(make_config(base)) == []
    assert entries(base) == []


@pytest.mark.posix
def test_in_place_never_changes_the_mode_of_the_units_parent(unit):
    parent = unit.parent
    parent.chmod(0o555)
    try:
        with pytest.raises(OSError):
            remove(unit, make_config())
        assert stat.S_IMODE(parent.stat().st_mode) == 0o555
    finally:
        parent.chmod(0o755)


def test_a_member_that_cannot_be_looked_up_after_a_failed_move_is_an_error(
    unit, tmp_path, base, monkeypatch
):
    """Access denied does not say that the member is gone."""
    real = platform.lstat
    moved = []

    def move(src, dst):
        moved.append(src)
        src.rename(tmp_path / "hidden")
        raise FileNotFoundError(errno.ENOENT, "gone", str(src))

    def lstat(path):
        if moved:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real(path)

    monkeypatch.setattr(platform, "move", move)
    monkeypatch.setattr(platform, "lstat", lstat)
    with pytest.raises(FileNotFoundError) as raised:
        remove(unit, make_config(base))
    assert not isinstance(raised.value, Vanished)


def test_a_trash_dir_that_takes_no_entries_is_skipped(unit, tmp_path, monkeypatch, capsys):
    first, second = tmp_path / "first", tmp_path / "second"
    real = platform.writable
    monkeypatch.setattr(
        platform, "writable", lambda path: not path.is_relative_to(first) and real(path)
    )
    assert remove(unit, make_config(first, second)).removed == (0,)
    assert (second / ".housekeeping-trash").is_dir()
    assert str(first / ".housekeeping-trash") in capsys.readouterr().err.replace("\\\\", "\\")


def test_unknown_mount_points_refuse_the_delete(unit, base, monkeypatch):
    def fail():
        raise OSError(errno.EIO, "no list of volumes")

    monkeypatch.setattr(platform, "mount_points", fail)
    with pytest.raises(OSError, match="no list of volumes"):
        remove(unit, make_config(base))
    assert is_whole(unit) and not base.exists()


# Walk safety =====


def make_deep_tree(root: Path) -> None:
    """A tree whose full path is longer than PATH_MAX. Built relative to directory fds."""
    if WINDOWS:  # 260 without the long form
        bottom = long_path(root).joinpath(*["d" * 200] * 3)
        bottom.mkdir(parents=True)
        (bottom / "file").write_text("x")
        return
    limit = os.pathconf(root.parent, "PC_PATH_MAX")
    name = "d" * 200
    root.mkdir()
    fd = os.open(root, os.O_RDONLY)
    try:
        for _ in range(limit // len(name) + 2):
            os.mkdir(name, dir_fd=fd)
            child = os.open(name, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = child
        with open("file", "w", opener=lambda n, f: os.open(n, f, 0o644, dir_fd=fd)) as handle:
            handle.write("x")
    finally:
        os.close(fd)


@pytest.mark.parametrize("via", ["trash", "in place"])
def test_tree_deeper_than_path_max_is_removed(tmp_path, base, via):
    unit = tmp_path / "cache" / "deep"
    unit.parent.mkdir()
    make_deep_tree(unit)
    config = make_config(base) if via == "trash" else make_config()
    assert remove(unit, config).removed == (0,)
    assert not unit.exists()
    if via == "trash":
        assert entries(base) == []


def swapped_for_symlink(monkeypatch, victim: str, outside: Path):
    """lstat says that the name is a directory, but the name is a symlink to outside."""
    real = os.lstat

    def fake(path, *args, **kwargs):
        if os.path.basename(path) == victim:
            return real(outside)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake)


@pytest.mark.parametrize("via", ["trash", "in place"])
def test_directory_swapped_for_another_directory_is_not_entered(tmp_path, base, monkeypatch, via):
    outside = make_tree(tmp_path / "outside")
    unit = tmp_path / "cache" / "unit"
    make_tree(unit / "victim")
    swapped_for_symlink(monkeypatch, "victim", outside)  # lstat describes another directory
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover):
        remove(unit, config)
    [moved] = entries(base) if via == "trash" else siblings(unit.parent)
    assert (moved / "victim" / "a" / "b" / "file").read_text() == "x"
    assert (outside / "a" / "b" / "file").read_text() == "x"


@pytest.mark.parametrize("via", ["trash", "in place"])
def test_directory_swapped_for_symlink_never_deletes_outside(tmp_path, base, monkeypatch, via):
    outside = make_tree(tmp_path / "outside")
    unit = tmp_path / "cache" / "unit"
    unit.mkdir(parents=True)
    (unit / "victim").symlink_to(outside)
    swapped_for_symlink(monkeypatch, "victim", outside)
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover):
        remove(unit, config)
    assert (outside / "a" / "b" / "file").read_text() == "x"
    assert (outside / "top").read_text() == "y"


@pytest.mark.posix
def test_symlink_unit_whose_rename_is_denied_never_chmods_the_target(tmp_path, base, monkeypatch):
    target = make_tree(tmp_path / "target")
    target.chmod(0o500)
    link = tmp_path / "cache" / "link"
    link.parent.mkdir()
    link.symlink_to(target)

    def deny(src, dst):
        raise PermissionError(errno.EACCES, "denied", str(src))

    def forbidden(*args, **kwargs):
        raise AssertionError("must not chmod")

    monkeypatch.setattr(os, "rename", deny)
    monkeypatch.setattr(os, "chmod", forbidden)
    with pytest.raises(PermissionError):
        remove(link, make_config(base))
    assert stat.S_IMODE(target.stat().st_mode) == 0o500


@pytest.mark.posix
@pytest.mark.parametrize("via", ["trash", "in place"])
@pytest.mark.parametrize("grant", ["_grant_by_name", "_grant_self"])
def test_a_failed_grant_is_a_failure_even_for_enoent(tmp_path, base, monkeypatch, via, grant):
    unit = make_tree(tmp_path / "cache" / "unit")
    (unit / "a" / "b" / "file").chmod(0o000)
    mode = 0o000 if grant == "_grant_by_name" else 0o555
    (unit / "a" / "b").chmod(mode)

    def vanished(*args):
        raise FileNotFoundError(errno.ENOENT, "no such file", "/proc/self/fd/9")

    monkeypatch.setattr(f"housekeeping.platform._posix.FdDir.{grant}", vanished)
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover) as raised:
        remove(unit, config)
    assert raised.value.errno == errno.ENOENT  # the grant error, not a later ENOTEMPTY


@pytest.mark.posix
def test_parent_with_search_permission_only_is_enough_in_place(unit):
    unit.parent.chmod(0o333)
    assert remove(unit, make_config()).removed == (0,)
    unit.parent.chmod(0o700)
    assert not unit.exists()


@pytest.mark.posix
def test_trash_dir_with_search_permission_only_is_enough(unit, base):
    subdir = base / ".housekeeping-trash"
    subdir.mkdir(parents=True)
    subdir.chmod(0o300)
    assert remove(unit, make_config(base)).removed == (0,)
    subdir.chmod(0o700)
    assert not unit.exists()
    assert entries(base) == []


def test_mount_at_the_top_in_place_is_caught_by_lstat(unit, monkeypatch):
    real = os.lstat

    def fake(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        is_sibling = os.path.basename(path).startswith(".housekeeping-trash-")
        return with_device(result) if is_sibling else result

    monkeypatch.setattr(os, "lstat", fake)
    with pytest.raises(MountInTrash):
        remove(unit, make_config())
    [sibling] = siblings(unit.parent)
    assert (sibling / "a" / "b" / "file").exists()


def test_mount_at_the_top_in_place_is_caught_by_fstat(unit, monkeypatch):
    inode = unit.stat().st_ino
    real = os.fstat

    def fake(fd):
        result = real(fd)
        return with_device(result) if result.st_ino == inode else result

    monkeypatch.setattr(os, "fstat", fake)
    with pytest.raises(Leftover, match="was replaced"):
        remove(unit, make_config())
    [sibling] = siblings(unit.parent)
    assert (sibling / "a" / "b" / "file").exists()


@pytest.mark.posix
def test_root_fd_is_closed_when_fstat_of_the_root_fails(unit, monkeypatch):
    before = len(os.listdir("/dev/fd"))
    real = os.fstat
    calls = []

    def fake(fd):
        calls.append(fd)
        if len(calls) == 1:
            raise OSError(errno.EIO, "fstat failed")
        return real(fd)

    monkeypatch.setattr(os, "fstat", fake)
    with pytest.raises(OSError, match="fstat failed"):
        trash._delete(unit, grantable=False)
    assert len(os.listdir("/dev/fd")) == before
    assert (unit / "a" / "b" / "file").exists()


def test_in_place_log_comes_after_the_delete(unit, monkeypatch, capsys):
    deny_unlink(monkeypatch, unit, "file")
    with pytest.raises(OSError):
        remove(unit, make_config())
    assert "deleted in place" not in capsys.readouterr().err


def test_purge_returns_errors_without_logging_them(base, capsys):
    trash_dir = base / ".housekeeping-trash"
    (trash_dir / HEX16).mkdir(parents=True)
    with unlistable(trash_dir):
        assert len(purge(make_config(base))) == 1
    assert capsys.readouterr().err == ""


# Purge =====


def test_purge_removes_only_own_entries(tmp_path, base):
    trash_dir = base / ".housekeeping-trash"
    make_tree(trash_dir / "1111111111111111")
    (trash_dir / "1111111111111111" / "a").chmod(0o000)
    make_tree(trash_dir / "2222222222222222")
    keep = [
        trash_dir / "readme",
        trash_dir / "ABCDEF0123456789",
        trash_dir / "0123456789abcde",
        trash_dir / "0123456789abcdef0",
        trash_dir / "0123456789abcdeg",
        *([] if WINDOWS else [trash_dir / "0123456789abcdef\n"]),  # Windows refuses the name
        trash_dir / "0123456789abcdef-claimed2",
        trash_dir / "0123456789abcdef-claimed-claimed",
    ]
    make_tree(trash_dir / "3333333333333333-claimed")
    for path in keep:
        path.mkdir()
    sibling = base / "other"
    sibling.write_text("mine")
    outside = make_tree(tmp_path / "outside")
    (trash_dir / "bbbbbbbbbbbbbbbb").symlink_to(outside)
    assert purge(make_config(base)) == []
    assert sorted(path.name for path in trash_dir.iterdir()) == sorted(path.name for path in keep)
    assert sibling.read_text() == "mine"
    assert (outside / "a" / "b" / "file").exists()


def test_purge_without_trash_dirs_is_quiet(base):
    assert purge(make_config(base)) == []
    assert purge(make_config()) == []
    assert not base.exists()


def test_purge_reports_an_unreadable_trash_dir(base):
    trash_dir = base / ".housekeeping-trash"
    (trash_dir / HEX16).mkdir(parents=True)
    with unlistable(trash_dir):
        errors = purge(make_config(base))
    assert len(errors) == 1


# Units of several members =====


@pytest.fixture
def three(tmp_path):
    """Three members, each a tree in a parent of its own."""
    return tuple(make_tree(tmp_path / name / "unit") for name in ("one", "two", "three"))


def is_whole(unit: Path) -> bool:
    return (unit / "a" / "b" / "file").read_text() == "x" and (unit / "top").read_text() == "y"


@pytest.mark.parametrize("via", ["trash", "in place"])
def test_every_member_moves_before_any_is_deleted(three, base, monkeypatch, via):
    present = []
    real = trash._delete

    def spy(path, **kwargs):
        present.append([member.exists() for member in three])
        return real(path, **kwargs)

    monkeypatch.setattr(trash, "_delete", spy)
    outcome = remove(Group(three), make_config(base) if via == "trash" else make_config())
    assert outcome.removed == (0, 1, 2) and not outcome.kept
    assert present == [[False] * 3] * 3
    assert [siblings(member.parent) for member in three] == [[]] * 3


@pytest.mark.posix
@pytest.mark.parametrize("via", ["trash", "in place"])
def test_group_rolls_back_when_second_member_fails(three, base, via):
    first, second, _ = three
    first.chmod(0o555)  # the move needs write access, and the member returns with its own mode
    second.parent.chmod(0o500)
    with pytest.raises(PermissionError):
        remove(Group(three), make_config(base) if via == "trash" else make_config())
    assert all(is_whole(member) for member in three)
    assert stat.S_IMODE(first.stat().st_mode) == 0o555
    assert siblings(first.parent) == []
    if via == "trash":
        assert entries(base) == []


def test_refused_member_rolls_back_the_group(three, base, monkeypatch):
    refuse(monkeypatch, three[2], InUse(errno.EBUSY, "in use"))
    with pytest.raises(InUse):
        remove(Group(three), make_config(base))
    assert all(is_whole(member) for member in three)


def test_member_that_vanished_is_skipped(three, base):
    shutil.rmtree(three[1])
    assert remove(Group(three), make_config(base)).removed == (0, 2)
    assert not three[0].exists() and not three[2].exists()


def test_group_of_vanished_members_is_vanished(tmp_path, base):
    with pytest.raises(Vanished):
        remove(Group((tmp_path / "x", tmp_path / "y")), make_config(base))


def test_mount_in_a_later_member_moves_nothing(three, base, monkeypatch):
    mounts(monkeypatch, three[2] / "a")
    with pytest.raises(MountInUnit):
        remove(Group(three), make_config(base))
    assert all(is_whole(member) for member in three) and not base.exists()


def test_group_is_kept_whole_when_one_member_has_no_trash_dir(three, base, monkeypatch):
    real = platform.move

    def fake(src, dst):
        if Path(src) == three[1]:
            raise OSError(errno.EXDEV, "cross-device", str(dst))
        return real(src, dst)

    monkeypatch.setattr(platform, "move", fake)
    outcome = remove(Group(three), make_config(base), in_place=False)
    assert outcome.kept and outcome.removed == ()
    assert all(is_whole(member) for member in three)


def test_trash_dir_inside_another_member_is_skipped(three, tmp_path):
    inside, outside = three[1] / "trash", tmp_path / "outside"
    assert remove(Group(three), make_config(inside, outside)).removed == (0, 1, 2)
    assert not any(member.exists() for member in three) and entries(outside) == []


def test_leftover_in_one_member_does_not_stop_the_others(three, base, monkeypatch):
    (three[0] / "stuck").write_text("x")
    (three[2] / "stuck").write_text("x")
    deny_unlink(monkeypatch, three[0], "stuck")
    with pytest.raises(Leftover) as raised:
        remove(Group(three), make_config(base))
    assert raised.value.removed == (0, 1, 2) and len(raised.value.others) == 1
    assert not any(member.exists() for member in three)
    assert [(entry / "stuck").exists() for entry in entries(base)] == [True, True]


@pytest.mark.parametrize("via", ["trash", "in place"])
@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_rollback_never_replaces_what_the_tool_recreated(tmp_path, base, monkeypatch, kind, via):
    first, second = tmp_path / "one" / "unit", make_tree(tmp_path / "two" / "unit")
    first.parent.mkdir()

    def make(text):
        if kind == "file":
            first.write_text(text)
        else:
            first.symlink_to(text)

    make("old")
    refused = PermissionError(errno.EACCES, "denied")
    refuse(monkeypatch, second, refused, before=lambda: make("new"))
    with pytest.raises(Leftover) as raised:
        remove(Group((first, second)), make_config(base) if via == "trash" else make_config())
    assert raised.value.removed == (0,)
    assert raised.value.refusal is refused and raised.value.others == ()
    assert (first.read_text() if kind == "file" else os.readlink(first)) == "new"
    assert is_whole(second)
    assert siblings(first.parent) == []
    if via == "trash":
        assert entries(base) == []


def test_a_missing_trash_dir_is_the_refusal_when_another_member_cannot_go_back(
    three, base, monkeypatch
):
    first, second, _ = three
    cross_device = OSError(errno.EXDEV, "cross-device")
    refuse(monkeypatch, second, cross_device, before=lambda: make_tree(first))
    with pytest.raises(Leftover) as raised:
        remove(Group(three), make_config(base), in_place=False)
    assert raised.value.removed == (0,) and raised.value.others == ()
    assert str(raised.value.refusal) == f"no trash dir on the file system of {second}"
    assert is_whole(second)


def test_rollback_ends_at_the_first_member_that_cannot_go_back(tmp_path, base, monkeypatch):
    members = [make_tree(tmp_path / name / "unit") for name in ("1", "2", "3", "4")]

    def recreate():
        members[1].mkdir()
        (members[1] / "new").write_text("new")

    refuse(monkeypatch, members[3], InUse(errno.EBUSY, "in use"), before=recreate)
    with pytest.raises(Leftover) as raised:
        remove(Group(tuple(members)), make_config(base))
    assert raised.value.removed == (0, 1)
    assert not members[0].exists()  # deleted, not restored
    assert [path.name for path in members[1].iterdir()] == ["new"]
    assert is_whole(members[2]) and is_whole(members[3])
    assert entries(base) == []


# Interleavings =====


class Killed(BaseException):
    """Stands for a kill of the process."""


def strand(unit: Path, config: Config, monkeypatch) -> None:
    """Kill `remove` between the rename and the delete."""

    def kill(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", kill)
        with pytest.raises(Killed):
            remove(unit, config)
    assert not unit.exists()


@pytest.fixture(params=["trash", "in place"])
def via(request):
    return request.param


@pytest.fixture
def config(via, base):
    return make_config(base) if via == "trash" else make_config()


def test_rollback_during_a_purge_never_restores_a_partly_emptied_unit(
    three, base, monkeypatch, via, config
):
    first, second, _ = three
    halfway, resume = threading.Event(), threading.Event()
    errors = []
    kind = dir_type(first)
    real = kind.unlink

    def run_purge():
        try:
            errors.extend(purge(config))
        finally:
            halfway.set()  # a purge that deletes nothing must not block the rollback

    purger = threading.Thread(target=run_purge)

    def unlink(self, name):
        real(self, name)
        if threading.current_thread() is purger and not halfway.is_set():
            halfway.set()
            resume.wait()

    def start_purge():
        purger.start()
        halfway.wait()

    monkeypatch.setattr(kind, "unlink", unlink)
    refuse(monkeypatch, second, InUse(errno.EBUSY, "in use"), before=start_purge)
    try:
        with pytest.raises(OSError):
            remove(Group((first, second)), config)
        assert not first.exists() or is_whole(first)
    finally:
        resume.set()
        purger.join()
    assert not first.exists() or is_whole(first)
    assert is_whole(second) and errors == []
    assert left(via, first, base) == []


def test_purge_skips_an_entry_that_a_rollback_took_first(
    unit, base, monkeypatch, capsys, via, config
):
    strand(unit, config, monkeypatch)
    [entry] = left(via, unit, base)
    back = lambda: platform.move_back(entry, unit)
    fired = before(monkeypatch, platform, "move", back, when=lambda src, dst: src == entry)
    capsys.readouterr()
    assert purge(config) == []
    assert fired()
    assert is_whole(unit) and left(via, unit, base) == []
    assert str(entry) in capsys.readouterr().err


@pytest.mark.posix  # a file goes back by link and unlink: Windows has no spare name
def test_a_file_is_back_although_a_purge_claimed_its_spare_name(
    tmp_path, base, monkeypatch, via, config
):
    first, second = tmp_path / "one" / "unit", make_tree(tmp_path / "two" / "unit")
    first.parent.mkdir()
    first.write_text("x")
    refused = PermissionError(errno.EACCES, "denied")
    refuse(monkeypatch, second, refused)
    errors = []
    claim = lambda: errors.extend(purge(config))
    fired = before(monkeypatch, os, "unlink", claim, when=lambda path: os.path.isabs(path))
    with pytest.raises(PermissionError) as raised:
        remove(Group((first, second)), config)
    assert fired()
    assert raised.value is refused and errors == []
    assert first.read_text() == "x" and first.stat().st_nlink == 1
    assert left(via, first, base) == []


@pytest.mark.parametrize(
    "step",
    ["lstat", "open", pytest.param("grant", marks=pytest.mark.posix), "names", "unlink", "rmdir"],
)
@pytest.mark.parametrize("run", ["remove", "purge"])
def test_a_purge_that_takes_over_at_any_step_of_a_delete_causes_no_error(
    unit, base, monkeypatch, via, config, run, step
):
    (unit / "a" / "b").chmod(0o000)  # so that the delete needs a grant
    if run == "purge":
        strand(unit, config, monkeypatch)
    errors = []
    fired = before(monkeypatch, dir_type(unit.parent), step, lambda: errors.extend(purge(config)))
    if run == "remove":
        assert remove(unit, config).removed == (0,)
    else:
        assert purge(config) == []
    assert fired()
    assert errors == [] and not unit.exists() and left(via, unit, base) == []


def test_a_claim_refused_as_in_use_is_skipped(unit, base, monkeypatch, via, config):
    strand(unit, config, monkeypatch)
    [entry] = left(via, unit, base)
    with monkeypatch.context() as patch:
        refuse(patch, entry, InUse(errno.EBUSY, "in use"))
        assert purge(config) == []
    assert is_whole(entry)
    assert purge(config) == []
    assert left(via, unit, base) == []


@pytest.mark.parametrize("step", ["open", "unlink", "rmdir"])
@pytest.mark.parametrize("run", ["remove", "purge"])
def test_a_delete_refused_because_another_run_has_the_entry_open_is_no_error(
    unit, base, monkeypatch, capsys, via, config, run, step
):
    if run == "purge":
        strand(unit, config, monkeypatch)
    kind = dir_type(unit.parent)

    def refused(self, name, *args):
        raise InUse(errno.EBUSY, "open in another run", str(self.path / name))

    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(kind, step, refused)
        if run == "remove":
            assert remove(unit, config).removed == (0,)
        else:
            assert purge(config) == []
    assert "open in another run" in capsys.readouterr().err
    assert not unit.exists() and len(left(via, unit, base)) == 1
    assert purge(config) == []
    assert left(via, unit, base) == []


def claimed_in_vain(via, unit, base, config, monkeypatch) -> Path:
    """The entry of the unit after a purge that claimed it and could not delete its file."""
    strand(unit, config, monkeypatch)
    with monkeypatch.context() as patch:
        deny_unlink(patch, unit.parent, "file")
        assert len(purge(config)) == 1
    [entry] = left(via, unit, base)
    return entry


@pytest.mark.parametrize("run", ["remove", "purge"])
def test_a_delete_in_a_directory_that_another_process_holds_is_no_error(
    unit, base, monkeypatch, capsys, via, config, run
):
    if run == "purge":
        claimed_in_vain(via, unit, base, config, monkeypatch)

    def refused(path, **options):
        raise InUse(errno.EBUSY, "held by another process", str(path))

    capsys.readouterr()
    with monkeypatch.context() as patch:
        hold = lambda: patch.setattr(platform, "open_dir", refused)
        before(patch, trash, "_delete", hold)
        if run == "remove":
            assert remove(unit, config).removed == (0,)
        else:
            assert purge(config) == []
    assert "held by another process" in capsys.readouterr().err
    assert not unit.exists() and len(left(via, unit, base)) == 1
    assert purge(config) == []
    assert left(via, unit, base) == []


def test_a_leftover_is_claimed_once(unit, base, monkeypatch, via, config):
    """A rename on every run would change the times of the directory around it for good."""
    entry = claimed_in_vain(via, unit, base, config, monkeypatch)
    assert entry.name.endswith("-claimed")
    changed = entry.parent.stat().st_ctime_ns
    with monkeypatch.context() as patch:
        deny_unlink(patch, unit.parent, "file")
        for _ in range(3):
            [message] = purge(config)
            assert str(entry) in message
    assert left(via, unit, base) == [entry]
    assert entry.parent.stat().st_ctime_ns == changed
    assert purge(config) == []
    assert left(via, unit, base) == []


def test_a_claimed_leftover_that_holds_a_mount_is_not_deleted(unit, base, monkeypatch, via, config):
    entry = claimed_in_vain(via, unit, base, config, monkeypatch)
    assert entry.name.endswith("-claimed")
    with monkeypatch.context() as patch:
        mounts(patch, entry / "a")
        [message] = purge(config)
    assert "mount point" in message
    assert (entry / "a" / "b" / "file").exists()


def test_a_purge_killed_after_its_claim_is_finished_by_the_next(
    unit, base, monkeypatch, via, config
):
    strand(unit, config, monkeypatch)

    def kill(*args, **kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(trash, "_delete", kill)
        with pytest.raises(Killed):
            purge(config)
    [entry] = left(via, unit, base)
    assert entry.name.endswith("-claimed") and is_whole(entry)
    assert purge(config) == []
    assert left(via, unit, base) == []


@pytest.mark.posix
def test_purge_empties_a_trash_dir_without_write_permission(unit, base, monkeypatch):
    strand(unit, make_config(base), monkeypatch)
    (base / ".housekeeping-trash").chmod(0o500)
    assert purge(make_config(base)) == []
    assert entries(base) == []


@pytest.mark.posix
def test_a_rollback_during_a_refused_claim_restores_the_units_own_mode(unit, base, monkeypatch):
    unit.chmod(0o555)
    strand(unit, make_config(base), monkeypatch)
    [entry] = entries(base)
    entry.parent.chmod(0o500)
    refused = []

    def roll_back():
        REAL_CHMOD(entry.parent, 0o700)  # another purge has granted it
        platform.move_back(entry, unit)

    def second_try(src, dst):
        refused.append(src)
        return len(refused) == 2

    fired = before(monkeypatch, os, "rename", roll_back, when=second_try)
    assert purge(make_config(base)) == []
    assert fired()
    assert is_whole(unit) and entries(base) == []
    assert stat.S_IMODE(unit.stat().st_mode) == 0o555


# Siblings and the recorded directories =====


def test_in_place_unit_goes_through_sibling(unit, base, monkeypatch, capsys):
    base.mkdir()
    other_device(monkeypatch, base)
    seen = []
    real = trash._delete

    def spy(path, **kwargs):
        seen.append((path, is_whole(path), unit.exists()))
        return real(path, **kwargs)

    monkeypatch.setattr(trash, "_delete", spy)
    assert remove(unit, make_config(base)).removed == (0,)
    [(path, whole, unit_existed)] = seen
    hex16 = path.name.removeprefix(".housekeeping-trash-")
    assert path.parent == unit.parent and len(hex16) == 16 and set(hex16) <= set(HEX16)
    assert whole and not unit_existed
    assert siblings(unit.parent) == []
    assert "deleted in place: no trash dir on " in capsys.readouterr().err


def test_the_record_is_durable_before_the_first_rename(tmp_path, monkeypatch):
    calls = []
    replace, move = os.replace, platform.move
    spy_on_sync(monkeypatch, calls.append)
    monkeypatch.setattr(os, "replace", lambda *a: (replace(*a), calls.append("replace")))
    monkeypatch.setattr(platform, "move", lambda *a: (calls.append("move"), move(*a)))
    parent = tmp_path / "cache"
    remove(make_tree(parent / "one"), make_config())
    [record] = records()
    assert record.name == hashlib.sha256(os.fsencode(parent)).hexdigest()
    assert record.read_bytes() == os.fsencode(parent)
    # NTFS logs the changes of its directories in order, so there they need no sync.
    directories = [] if WINDOWS else [record.parent.stat().st_ino, state_dir().stat().st_ino]
    assert calls == [record.stat().st_ino, "replace", *directories, "move"]


@pytest.fixture
def syncs(monkeypatch):
    """The names of the files and directories that are synced, in order."""
    calls = []
    kind, sync, sync_file = dir_type(Path.cwd()), dir_type(Path.cwd()).sync, platform.sync_file
    monkeypatch.setattr(kind, "sync", lambda self: (sync(self), calls.append(self.path.name)))
    monkeypatch.setattr(platform, "sync_file", lambda fd: (sync_file(fd), calls.append("record")))
    return calls


FIRST = ["record", "sibling-dirs", "housekeeping"]


def new_process(monkeypatch):
    monkeypatch.setattr(sibling_dirs, "_durable", {})


def test_each_directory_is_synced_once_for_many_units(tmp_path, syncs):
    for name in "abc":
        remove(make_tree(tmp_path / "cache" / name), make_config())
    assert syncs == FIRST
    remove(make_tree(tmp_path / "other" / "unit"), make_config())
    assert syncs == [*FIRST, *FIRST]


def test_records_of_earlier_runs_are_synced_together(tmp_path, monkeypatch, syncs):
    """Another run can have made a record without having synced its name yet."""
    for name in "abc":
        remove(make_tree(tmp_path / name / "unit"), make_config())
    new_process(monkeypatch)
    syncs.clear()
    for name in "abc":
        remove(make_tree(tmp_path / name / "unit"), make_config())
    assert syncs == FIRST[1:]


def test_a_record_that_another_run_makes_later_is_synced(tmp_path, monkeypatch, syncs):
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    with monkeypatch.context() as patch:
        new_process(patch)
        remove(make_tree(tmp_path / "b" / "unit"), make_config())
    syncs.clear()
    remove(make_tree(tmp_path / "b" / "unit"), make_config())
    assert syncs == FIRST[1:]


@pytest.mark.parametrize("lost", ["record", "directory"])
@pytest.mark.parametrize("next_unit", ["same parent", "new parent"])
def test_a_record_that_another_run_wrote_again_is_not_taken_as_synced(
    tmp_path, syncs, lost, next_unit
):
    """The user deletes what this run synced, and another run has not synced it yet."""
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    [record] = records()
    content = record.read_bytes()
    # Moved, not deleted: the new file then has another inode for certain.
    (record if lost == "record" else record.parent).rename(tmp_path / "deleted")
    record.parent.mkdir(exist_ok=True)
    record.write_bytes(content)
    syncs.clear()
    known = next_unit == "same parent"
    remove(make_tree(tmp_path / ("a" if known else "b") / "unit"), make_config())
    assert syncs == (FIRST[1:] if known else FIRST)


@pytest.mark.posix  # on Windows, st_ctime is the time of the creation
def test_a_record_that_was_written_again_in_place_is_not_taken_as_synced(tmp_path, syncs):
    """As a new file that got the inode of the deleted one: only the time tells them apart."""
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    [record] = records()
    content, synced = record.read_bytes(), record.stat()
    while record.stat().st_ctime_ns == synced.st_ctime_ns:  # until the clock of the disk goes on
        record.write_bytes(content)
    assert record.stat().st_ino == synced.st_ino
    syncs.clear()
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    assert syncs == FIRST[1:]


def test_a_record_that_another_run_wrote_again_during_the_sync_is_synced(
    tmp_path, monkeypatch, syncs
):
    """The new file comes after the sync of its directory, which so does not cover its name."""

    def write_again():
        [record] = records()
        content = record.read_bytes()
        record.rename(tmp_path / "deleted")
        record.write_bytes(content)

    at_state_dir = lambda directory: directory == state_dir()
    written_again = before(monkeypatch, sibling_dirs, "_sync", write_again, at_state_dir)
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    assert written_again()
    syncs.clear()
    remove(make_tree(tmp_path / "a" / "unit"), make_config())
    assert syncs == FIRST[1:]


@pytest.mark.parametrize("damage", ["record deleted", "record changed", "directory deleted"])
def test_a_lost_record_is_written_and_synced_again(unit, syncs, damage):
    remove(make_tree(unit.parent / "first"), make_config())
    [record] = records()
    if damage == "record changed":
        record.write_bytes(b"/elsewhere")
    else:
        record.unlink()
    if damage == "directory deleted":
        record.parent.rmdir()
    syncs.clear()
    remove(unit, make_config())
    assert record.read_bytes() == os.fsencode(unit.parent)
    assert syncs == FIRST


def test_a_sync_that_failed_is_done_again(unit, monkeypatch, syncs):
    def fail(self):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as patch:
        patch.setattr(dir_type(unit.parent), "sync", fail)
        with pytest.raises(OSError):
            remove(unit, make_config())
    assert is_whole(unit)
    syncs.clear()
    remove(unit, make_config())
    assert syncs == ["sibling-dirs", "housekeeping"]


def test_unit_stays_when_the_record_cannot_be_written(unit):
    state_dir().mkdir(parents=True)
    (state_dir() / "sibling-dirs").write_text("in the way")
    with pytest.raises(OSError):
        remove(unit, make_config())
    assert is_whole(unit) and siblings(unit.parent) == []


def test_purge_finishes_a_killed_delete_under_a_symlinked_parent(unit, tmp_path, monkeypatch):
    alias = tmp_path / "alias"
    alias.symlink_to(unit.parent)
    strand(alias / "unit", make_config(), monkeypatch)
    alias.unlink()
    assert len(siblings(unit.parent)) == 1
    assert purge(make_config()) == []
    assert siblings(unit.parent) == []


@pytest.mark.parametrize("refused", [False, True])
def test_a_parent_symlink_that_changes_after_the_move_has_no_effect(
    three, tmp_path, base, monkeypatch, config, refused
):
    first, second, _ = three
    alias, other = tmp_path / "alias", tmp_path / "other"
    alias.symlink_to(first.parent)
    other.mkdir()

    def retarget():
        alias.unlink()
        alias.symlink_to(other)

    group = Group((alias / "unit", second))
    if refused:
        refuse(monkeypatch, second, InUse(errno.EBUSY, "in use"), before=retarget)
        with pytest.raises(InUse):
            remove(group, config)
        assert is_whole(first)
    else:
        fired = before(monkeypatch, platform, "move", retarget, when=lambda src, dst: src == second)
        assert remove(group, config).removed == (0, 1)
        assert fired()
        assert not first.exists()
    assert siblings(first.parent) == [] and list(other.iterdir()) == []


def test_purge_deletes_only_exact_sibling_names(tmp_path):
    parent = tmp_path / "cache"
    remove(make_tree(parent / "unit"), make_config())
    prefix = ".housekeeping-trash-"
    outside = make_tree(tmp_path / "outside")
    make_tree(parent / f"{prefix}1111111111111111")
    (parent / f"{prefix}2222222222222222").symlink_to(outside)
    keep = [
        HEX16, ".housekeeping-trash", prefix, f"{prefix}{HEX16[1:]}", f"{prefix}{HEX16}0",
        f"{prefix}{HEX16[1:]}g", f"{prefix}{HEX16.upper()}", f"x{prefix}{HEX16}",
        f"{HEX16}-claimed", f"{prefix}{HEX16}-claimed2", f"{prefix}claimed",
        *([] if WINDOWS else [f"{prefix}{HEX16}\n"]),  # Windows refuses the name
    ]  # fmt: skip
    make_tree(parent / f"{prefix}3333333333333333-claimed")
    for name in keep:
        (parent / name).mkdir()
    assert purge(make_config()) == []
    assert sorted(path.name for path in parent.iterdir()) == sorted(keep)
    assert is_whole(outside)


def test_purge_that_fails_reports_and_a_later_one_finishes(unit, monkeypatch):
    strand(unit, make_config(), monkeypatch)
    with monkeypatch.context() as patch:
        deny_unlink(patch, unit.parent, "file")
        assert len(purge(make_config())) == 1
    [sibling] = siblings(unit.parent)
    with monkeypatch.context() as patch:
        mounts(patch, sibling / "a")
        assert len(purge(make_config())) == 1
    assert sibling.exists()
    assert purge(make_config()) == []
    assert siblings(unit.parent) == []


def test_a_missing_or_swapped_directory_is_purged_once_it_is_back(unit, monkeypatch, capsys):
    parent, away = unit.parent, unit.parent.with_name("away")
    strand(unit, make_config(), monkeypatch)
    parent.rename(away)
    capsys.readouterr()
    assert purge(make_config()) == []
    assert str(parent) in capsys.readouterr().err
    parent.mkdir()  # another disk at the same path
    assert purge(make_config()) == []
    parent.rmdir()
    away.rename(parent)
    assert purge(make_config()) == []
    assert siblings(parent) == [] and len(records()) == 1


def test_a_recorded_directory_that_cannot_be_listed_names_its_record(unit, monkeypatch):
    strand(unit, make_config(), monkeypatch)
    [record] = records()
    with unlistable(unit.parent, 0o300):
        [message] = purge(make_config())
        quoted = message.replace("\\\\", "\\")  # an OSError quotes its path
        assert str(unit.parent) in quoted and str(record) in quoted
        if not WINDOWS:
            assert stat.S_IMODE(unit.parent.stat().st_mode) == 0o300
        record.unlink()
        assert purge(make_config()) == []


@pytest.mark.posix
def test_purge_never_changes_the_mode_of_a_recorded_directory(unit, monkeypatch):
    strand(unit, make_config(), monkeypatch)
    unit.parent.chmod(0o500)
    assert len(purge(make_config())) == 1
    assert stat.S_IMODE(unit.parent.stat().st_mode) == 0o500
    [sibling] = siblings(unit.parent)
    assert is_whole(sibling)


@pytest.mark.parametrize("data", [b"", b".", b"\0"])
def test_a_damaged_record_is_reported_and_leads_nowhere(tmp_path, monkeypatch, data):
    remove(make_tree(tmp_path / "cache" / "unit"), make_config())
    [record] = records()
    record.write_bytes(data)
    monkeypatch.chdir(tmp_path)
    lookalike = make_tree(tmp_path / f".housekeeping-trash-{HEX16}")
    [message] = purge(make_config())
    assert str(record) in message and is_whole(lookalike)


@pytest.mark.parametrize("data", [b"", b"/elsewhere"])
def test_a_damaged_record_is_written_again_before_the_next_sibling(unit, monkeypatch, data):
    remove(make_tree(unit.parent / "first"), make_config())
    [record] = records()
    record.write_bytes(data)
    strand(unit, make_config(), monkeypatch)
    assert record.read_bytes() == os.fsencode(unit.parent)
    assert purge(make_config()) == []
    assert siblings(unit.parent) == []


def test_purge_ignores_the_temporary_file_of_a_killed_writer():
    (state_dir() / "sibling-dirs").mkdir(parents=True)
    (state_dir() / "sibling-dirs" / "tmpabc.tmp").write_bytes(b"/some")
    assert purge(make_config()) == []


@pytest.mark.linux
def test_a_recorded_path_can_hold_a_newline_and_undecodable_bytes(tmp_path, monkeypatch):
    unit = make_tree(tmp_path / os.fsdecode(b"new\nline \xff") / "unit")
    strand(unit, make_config(), monkeypatch)
    [record] = records()
    assert record.read_bytes() == os.fsencode(unit.parent)
    assert purge(make_config()) == []
    assert siblings(unit.parent) == []
