import errno
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from housekeeping import trash
from housekeeping.config import Config
from housekeeping.platform import _posix
from housekeeping.trash import Leftover, MountInTrash, MountInUnit, purge, remove

HEX16 = "0123456789abcdef"
REAL_CHMOD = os.chmod  # tests patch os.chmod, and the cleanup must not see that


def make_config(*dirs: Path) -> Config:
    return Config(trash_dirs=tuple(dirs), log_path=None, log_count=5, log_age=None, log_size=None)


def make_tree(root: Path) -> Path:
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "file").write_text("x")
    (root / "top").write_text("y")
    return root


def entries(base: Path) -> list[Path]:
    return sorted((base / ".housekeeping-trash").iterdir())


def mounts(monkeypatch, *paths: Path) -> None:
    parts = [SimpleNamespace(mountpoint=str(path)) for path in paths]
    monkeypatch.setattr(psutil, "disk_partitions", lambda all=False: parts)


def with_device(result: os.stat_result, delta: int = 1) -> os.stat_result:
    return os.stat_result((result[0], result[1], result.st_dev + delta, *tuple(result)[3:]))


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
    assert remove(unit, make_config(base)) is True
    assert not unit.exists()
    [(path, complete, unit_existed)] = seen
    assert path.parent == base / ".housekeeping-trash"
    assert len(path.name) == 16 and set(path.name) <= set(HEX16)
    assert complete and not unit_existed
    assert entries(base) == []


def test_tool_never_sees_partial_unit(unit, base, monkeypatch):
    monkeypatch.setattr(trash, "_delete", lambda *args, **kwargs: None)
    assert remove(unit, make_config(base)) is True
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
    assert remove(unit, make_config(base)) is True
    assert (base / ".housekeeping-trash").is_dir()
    assert stat.S_IMODE((base / ".housekeeping-trash").stat().st_mode) == 0o700


def test_missing_trash_dir_counts_by_its_nearest_existing_parent(unit, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    first, second = other / "missing" / "trash", tmp_path / "second"
    other_device(monkeypatch, other)
    remove(unit, make_config(first, second))
    assert not (other / "missing").exists()
    assert (second / ".housekeeping-trash").is_dir()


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
        assert remove(unit, make_config(first, second)) is True
    finally:
        locked.chmod(0o755)
    assert (second / ".housekeeping-trash").is_dir()
    assert str(first) in capsys.readouterr().err


def test_no_trash_dir_deletes_in_place(unit, base, monkeypatch, capsys):
    base.mkdir()
    other_device(monkeypatch, base)
    assert remove(unit, make_config(base)) is True
    assert not unit.exists()
    assert not (base / ".housekeeping-trash").exists()
    assert "deleted in place: no trash dir on " in capsys.readouterr().err


def test_no_trash_dir_with_in_place_false_keeps_unit(unit, base, monkeypatch):
    base.mkdir()
    other_device(monkeypatch, base)
    assert remove(unit, make_config(base), in_place=False) is False
    assert (unit / "a" / "b" / "file").read_text() == "x"
    assert not (base / ".housekeeping-trash").exists()


def test_no_trash_dirs_at_all(unit):
    assert remove(unit, make_config(), in_place=False) is False
    assert unit.exists()
    assert remove(unit, make_config()) is True
    assert not unit.exists()


@pytest.mark.parametrize("mode", [0o555, 0o000, 0o200])
@pytest.mark.parametrize("via", ["trash", "in place"])
def test_readonly_dirs_removed(unit, base, mode, via):
    (unit / "a" / "b" / "file").chmod(0o000)
    (unit / "a" / "b").chmod(mode)
    (unit / "a").chmod(mode)
    config = make_config(base) if via == "trash" else make_config()
    assert remove(unit, config) is True
    assert not unit.exists()
    if via == "trash":
        assert entries(base) == []


def test_readonly_unit_renamed(unit, base):
    unit.chmod(0o555)
    assert remove(unit, make_config(base)) is True
    assert not unit.exists()
    assert entries(base) == []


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
    assert remove(unit, make_config(base)) is True
    assert modes == [0o555, 0o755]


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
    real = os.rename

    def fake(src, dst):
        if Path(dst).is_relative_to(first):
            raise OSError(errno.EXDEV, "cross-device", str(dst))
        return real(src, dst)

    monkeypatch.setattr(os, "rename", fake)
    monkeypatch.setattr(trash, "_delete", lambda *args, **kwargs: None)
    assert remove(unit, make_config(first, second)) is True
    assert not unit.exists()
    assert len(entries(second)) == 1
    assert entries(first) == []


def test_exdev_everywhere_means_no_trash_dir(unit, base, monkeypatch):
    def fake(src, dst):
        raise OSError(errno.EXDEV, "cross-device", str(dst))

    monkeypatch.setattr(os, "rename", fake)
    assert remove(unit, make_config(base), in_place=False) is False
    assert unit.exists()
    assert remove(unit, make_config(base)) is True
    assert not unit.exists()


def test_trash_dir_inside_unit_refused(unit, tmp_path):
    inside, outside = unit / "trash", tmp_path / "outside"
    assert remove(unit, make_config(inside), in_place=False) is False
    assert not (inside / ".housekeeping-trash").exists()
    assert remove(unit, make_config(inside, outside)) is True
    assert not unit.exists()
    assert (outside / ".housekeeping-trash").is_dir()


def test_trash_dir_inside_unit_via_symlink_refused(unit, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(unit)
    assert remove(unit, make_config(link / "trash"), in_place=False) is False
    assert not (unit / "trash").exists()


# Symlinks =====


def test_symlink_unit_keeps_target(tmp_path, base):
    target = make_tree(tmp_path / "target")
    link = tmp_path / "cache" / "link"
    link.parent.mkdir()
    link.symlink_to(target)
    assert remove(link, make_config(base)) is True
    assert not link.is_symlink()
    assert (target / "a" / "b" / "file").read_text() == "x"


def test_symlink_unit_in_place_keeps_target(tmp_path):
    target = make_tree(tmp_path / "target")
    link = tmp_path / "link"
    link.symlink_to(target)
    assert remove(link, make_config()) is True
    assert not link.is_symlink()
    assert (target / "a" / "b" / "file").read_text() == "x"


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

    def spy(path, mode, **kwargs):
        chmodded.append(stat.S_ISLNK(os.lstat(path, dir_fd=kwargs.get("dir_fd")).st_mode))
        return real(path, mode, **kwargs)

    def spy_fchmod(fd, mode, _real=os.fchmod):
        chmodded.append(False)
        return _real(fd, mode)

    monkeypatch.setattr(os, "chmod", spy)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    monkeypatch.setattr(os, "supports_follow_symlinks", {*os.supports_follow_symlinks, spy})
    monkeypatch.setattr(os, "supports_dir_fd", {*os.supports_dir_fd, spy})
    try:
        assert remove(unit, make_config(base)) is True
        assert len(chmodded) >= 2 and not any(chmodded)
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

    monkeypatch.setattr(os, "rename", forbidden)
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
    assert remove(link, make_config(base)) is True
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


def test_mount_appearing_inside_unit_in_place_is_mount_in_unit(tmp_path, monkeypatch):
    unit = make_mnt_unit(tmp_path)
    fake_mount_named_mnt(monkeypatch)
    with pytest.raises(MountInUnit) as raised:
        remove(unit, make_config())
    assert not isinstance(raised.value, Leftover)
    assert (unit / "mnt" / "file").exists()


def test_purge_runs_mount_check(base, monkeypatch):
    entry = base / ".housekeeping-trash" / HEX16
    (entry / "inner").mkdir(parents=True)
    mounts(monkeypatch, entry / "inner")
    errors = purge(make_config(base))
    assert len(errors) == 1 and str(entry) in errors[0]
    assert (entry / "inner").exists()


# Failures and no-ops =====


def test_vanished_unit_is_noop(tmp_path, base):
    assert remove(tmp_path / "nothing", make_config(base)) is True
    assert not base.exists()


def test_unit_vanishing_during_rename_is_noop(unit, base, monkeypatch):
    def vanish(src, dst):
        shutil.rmtree(src)
        raise FileNotFoundError(errno.ENOENT, "gone", str(src))

    monkeypatch.setattr(os, "rename", vanish)
    assert remove(unit, make_config(base)) is True


def test_failed_rename_with_the_unit_still_there_is_an_error(unit, base, monkeypatch):
    def broken(src, dst):
        raise FileNotFoundError(errno.ENOENT, "no such directory", str(dst))

    monkeypatch.setattr(os, "rename", broken)
    with pytest.raises(FileNotFoundError):
        remove(unit, make_config(base))
    assert unit.exists()


def deny_unlink_of_file(monkeypatch):
    real = os.unlink

    def deny(path, *args, **kwargs):
        if os.path.basename(path) == "file":
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", deny)
    return real


def test_undeletable_file_raises_leftover_and_purge_retries(unit, base, monkeypatch):
    real = deny_unlink_of_file(monkeypatch)
    with pytest.raises(Leftover):
        remove(unit, make_config(base))
    assert not unit.exists()
    [entry] = entries(base)
    assert (entry / "a" / "b" / "file").exists()
    assert len(purge(make_config(base))) == 1
    monkeypatch.setattr(os, "unlink", real)
    assert purge(make_config(base)) == []
    assert entries(base) == []


def test_in_place_failure_is_a_plain_oserror(unit, monkeypatch):
    deny_unlink_of_file(monkeypatch)
    with pytest.raises(OSError) as raised:
        remove(unit, make_config())
    assert not isinstance(raised.value, Leftover)


def test_in_place_never_changes_the_mode_of_the_units_parent(unit):
    parent = unit.parent
    parent.chmod(0o555)
    try:
        with pytest.raises(OSError):
            remove(unit, make_config())
        assert stat.S_IMODE(parent.stat().st_mode) == 0o555
    finally:
        parent.chmod(0o755)


# Walk safety =====


def make_deep_tree(root: Path) -> None:
    """A tree whose full path is longer than PATH_MAX. Built relative to directory fds."""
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
    assert remove(unit, config) is True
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
    victim = make_tree(unit / "victim")
    swapped_for_symlink(monkeypatch, "victim", outside)  # lstat describes another directory
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover if via == "trash" else OSError):
        remove(unit, config)
    remaining = victim if via == "in place" else entries(base)[0] / "victim"
    assert (remaining / "a" / "b" / "file").read_text() == "x"
    assert (outside / "a" / "b" / "file").read_text() == "x"


@pytest.mark.parametrize("via", ["trash", "in place"])
def test_directory_swapped_for_symlink_never_deletes_outside(tmp_path, base, monkeypatch, via):
    outside = make_tree(tmp_path / "outside")
    unit = tmp_path / "cache" / "unit"
    unit.mkdir(parents=True)
    (unit / "victim").symlink_to(outside)
    swapped_for_symlink(monkeypatch, "victim", outside)
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover if via == "trash" else OSError):
        remove(unit, config)
    assert (outside / "a" / "b" / "file").read_text() == "x"
    assert (outside / "top").read_text() == "y"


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


def test_chmod_of_a_symlink_unit_is_skipped_without_lchmod(tmp_path, base, monkeypatch):
    """Without lchmod, the unit is checked again before the chmod."""
    target = make_tree(tmp_path / "target")
    target.chmod(0o500)
    link = tmp_path / "cache" / "link"
    link.parent.mkdir()
    link.symlink_to(target)
    monkeypatch.setattr(os, "supports_follow_symlinks", set())
    trash._chmod_unit(link, 0o777)
    assert stat.S_IMODE(target.stat().st_mode) == 0o500


def test_unit_chmod_without_lchmod_fails_closed(tmp_path, base, monkeypatch):
    unit = make_tree(tmp_path / "cache" / "unit")
    unit.chmod(0o555)
    monkeypatch.setattr(os, "supports_follow_symlinks", set())
    monkeypatch.delattr(os, "O_PATH", raising=False)

    def deny(src, dst):
        raise PermissionError(errno.EACCES, "denied", str(src))

    monkeypatch.setattr(os, "rename", deny)
    with pytest.raises(PermissionError):
        remove(unit, make_config(base))
    assert stat.S_IMODE(unit.stat().st_mode) == 0o555


@pytest.mark.parametrize("via", ["trash", "in place"])
@pytest.mark.parametrize("grant", ["_grant_by_name", "_fgrant"])
def test_a_failed_grant_is_a_failure_even_for_enoent(tmp_path, base, monkeypatch, via, grant):
    unit = make_tree(tmp_path / "cache" / "unit")
    (unit / "a" / "b" / "file").chmod(0o000)
    mode = 0o000 if grant == "_grant_by_name" else 0o555
    (unit / "a" / "b").chmod(mode)

    def vanished(*args):
        raise FileNotFoundError(errno.ENOENT, "no such file", "/proc/self/fd/9")

    monkeypatch.setattr(_posix, grant, vanished)
    config = make_config(base) if via == "trash" else make_config()
    with pytest.raises(Leftover if via == "trash" else OSError) as raised:
        remove(unit, config)
    assert raised.value.errno == errno.ENOENT  # the grant error, not a later ENOTEMPTY
    if via == "in place":
        assert unit.exists()


def test_parent_with_search_permission_only_is_enough_in_place(unit):
    unit.parent.chmod(0o333)
    assert remove(unit, make_config()) is True
    unit.parent.chmod(0o700)
    assert not unit.exists()


def test_trash_dir_with_search_permission_only_is_enough(unit, base):
    subdir = base / ".housekeeping-trash"
    subdir.mkdir(parents=True)
    subdir.chmod(0o300)
    assert remove(unit, make_config(base)) is True
    subdir.chmod(0o700)
    assert not unit.exists()
    assert entries(base) == []


def test_mount_at_the_top_in_place_is_caught_by_lstat(unit, monkeypatch):
    real = os.lstat

    def fake(path, *args, **kwargs):
        result = real(path, *args, **kwargs)
        return with_device(result) if os.path.basename(path) == "unit" else result

    monkeypatch.setattr(os, "lstat", fake)
    with pytest.raises(MountInUnit):
        remove(unit, make_config())
    assert (unit / "a" / "b" / "file").exists()


def test_mount_at_the_top_in_place_is_caught_by_fstat(unit, monkeypatch):
    inode = unit.stat().st_ino
    real = os.fstat

    def fake(fd):
        result = real(fd)
        return with_device(result) if result.st_ino == inode else result

    monkeypatch.setattr(os, "fstat", fake)
    with pytest.raises(OSError, match="was replaced"):
        remove(unit, make_config())
    assert (unit / "a" / "b" / "file").exists()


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
        trash._delete(unit, in_trash=False)
    assert len(os.listdir("/dev/fd")) == before
    assert (unit / "a" / "b" / "file").exists()


def test_in_place_log_comes_after_the_delete(unit, monkeypatch, capsys):
    deny_unlink_of_file(monkeypatch)
    with pytest.raises(OSError):
        remove(unit, make_config())
    assert "deleted in place" not in capsys.readouterr().err


def test_purge_returns_errors_without_logging_them(base, capsys):
    trash_dir = base / ".housekeeping-trash"
    (trash_dir / HEX16).mkdir(parents=True)
    trash_dir.chmod(0o000)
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
        trash_dir / "0123456789abcdef\n",
    ]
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
    trash_dir.chmod(0o000)
    try:
        errors = purge(make_config(base))
    finally:
        trash_dir.chmod(0o755)
    assert len(errors) == 1
