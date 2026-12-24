import errno
import os
from datetime import timedelta

import pytest
from conftest import deny_unlink, unlistable

from housekeeping import platform
from housekeeping.file_objects import reap_file_objects
from housekeeping.reap import Context, reap
from housekeeping.trash import purge


@pytest.fixture
def uv(tmp_path):
    root = tmp_path / "uv"
    (root / "files-v0").mkdir(parents=True)
    return root


def file_object(uv, name="ab12", *archives, size=100):
    """The object of a file of `size` bytes, with a hard link in each named archive."""
    path = uv / "files-v0" / name[:2] / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"x" * size)
    for archive in archives:
        (uv / "archive-v0" / archive).mkdir(parents=True, exist_ok=True)
        os.link(path, uv / "archive-v0" / archive / name)
    return path


def reap_objects(ctx, uv):
    reap_file_objects(ctx, [uv / "files-v0"])


def reap_archives(ctx, uv, *names):
    archives = [uv / "archive-v0" / name for name in names]
    assert reap(ctx, archives, age=timedelta(0), evidence=lambda _: 0.0) == archives


def start(monkeypatch, request, chore="uv"):
    monkeypatch.setattr("housekeeping.reap.used_paths", frozenset)
    ctx = Context.start(chore)
    request.addfinalizer(ctx.close)
    return ctx


@pytest.fixture
def ctx(monkeypatch, request):
    return start(monkeypatch, request)


def test_an_object_goes_only_when_no_archive_has_it(uv, ctx, capsys):
    unused = file_object(uv, "ab12")
    beside, used = file_object(uv, "cd12"), file_object(uv, "cd34", "a1")
    reap_objects(ctx, uv)
    assert not unused.exists() and not unused.parent.exists()
    assert not beside.exists() and used.read_bytes() == b"x" * 100
    assert (uv / "archive-v0" / "a1" / "cd34").exists()
    assert ctx.errors == [] and ctx.deleted == 2 and ctx.freed == 200
    assert "ab12" not in capsys.readouterr().err  # no line for each of many small units


def test_an_object_in_a_temporary_directory_of_uv_stays(uv, ctx):
    path = file_object(uv)
    (uv / ".tmpAbC").mkdir()
    os.link(path, uv / ".tmpAbC" / "module.py")
    reap_objects(ctx, uv)
    assert path.exists()


def test_the_copy_that_uv_did_not_finish_goes(uv, ctx):
    """uv writes `.tmp*` beside the object where it cannot make a hard link."""
    path = file_object(uv, "ab12").with_name(".tmpAbC")
    path.write_text("half")
    reap_objects(ctx, uv)
    assert not path.exists()


def test_an_object_of_an_archive_that_waits_in_the_trash_stays_until_that_goes(
    uv, ctx, monkeypatch
):
    path = file_object(uv, "ab12", "a1")
    with monkeypatch.context() as patch:
        deny_unlink(patch, uv, "ab12")
        reap_archives(ctx, uv, "a1")
        reap_objects(ctx, uv)
    assert not (uv / "archive-v0" / "a1").exists() and path.exists()
    assert purge(ctx.config) == []
    reap_objects(ctx, uv)
    assert not path.exists()


def test_what_is_no_object_stays(uv, ctx, tmp_path, capsys):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ab12").write_text("x")
    shard = file_object(uv).parent
    file_link, directory_link = shard / "link", uv / "files-v0" / "cd"
    file_link.symlink_to(outside / "ab12")
    directory_link.symlink_to(outside, target_is_directory=True)
    deeper, flat = shard / "deeper" / "x", uv / "files-v0" / "flat"
    deeper.parent.mkdir()
    deeper.write_text("x")
    flat.write_text("x")
    reap_objects(ctx, uv)
    assert not (shard / "ab12").exists() and ctx.deleted == 1 and ctx.errors == []
    assert file_link.is_symlink() and directory_link.is_symlink()
    assert (outside / "ab12").exists() and deeper.exists() and flat.exists()
    err = capsys.readouterr().err
    assert f"unknown uv cache entry {deeper.parent}" in err
    assert f"unknown uv cache entry {flat}" in err


def answer_lstat(monkeypatch, path, answer):
    real = platform.lstat
    monkeypatch.setattr(
        platform, "lstat", lambda each: answer(real(each)) if each == path else real(each)
    )


def test_an_object_whose_link_count_is_zero_stays_with_one_warning(uv, ctx, monkeypatch, capsys):
    path = file_object(uv)

    def without_count(info):
        return os.stat_result((*info[:3], 0, *info[4:]))

    answer_lstat(monkeypatch, path, without_count)
    reap_objects(ctx, uv)
    assert path.exists() and ctx.errors == []
    assert "link count is unknown" in capsys.readouterr().err


def test_an_object_that_cannot_be_looked_at_stays_with_an_error(uv, ctx, monkeypatch):
    path, other = file_object(uv, "ab12"), file_object(uv, "ab34")

    def fail(info):
        raise OSError(errno.EIO, "Input/output error", str(path))

    answer_lstat(monkeypatch, path, fail)
    reap_objects(ctx, uv)
    assert path.exists() and not other.exists()
    assert len(ctx.errors) == 1 and "Input/output error" in ctx.errors[0]


def test_an_unreadable_directory_is_an_error_and_the_others_are_cleaned(uv, ctx):
    path, other = file_object(uv, "ab12"), file_object(uv, "cd12")
    with unlistable(path.parent):
        reap_objects(ctx, uv)
    assert path.exists() and not other.exists() and len(ctx.errors) == 1


def test_an_empty_directory_goes(uv, ctx, capsys):
    (uv / "files-v0" / "ab").mkdir()
    reap_objects(ctx, uv)
    assert (uv / "files-v0").is_dir() and not (uv / "files-v0" / "ab").exists()
    assert "deleted" not in capsys.readouterr().err


@pytest.mark.parametrize("dry", [False, True])
def test_the_bytes_of_an_archive_count_once_and_only_when_its_objects_go(
    uv, ctx, monkeypatch, request, dry
):
    """`shared` keeps its object, because a2 has it. A dry run gives the same numbers."""
    file_object(uv, "ab12", "a1", size=1000)
    shared = file_object(uv, "ab34", "a1", "a2", size=5000)
    (uv / "archive-v0" / "a1" / "own").write_bytes(b"x" * 10)
    if dry:
        monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
        ctx = start(monkeypatch, request, "dry")
    before = sorted(uv.rglob("*"))
    reap_archives(ctx, uv, "a1")
    reap_objects(ctx, uv)
    assert (ctx.would_free if dry else ctx.freed) == 1010
    assert (ctx.would_delete if dry else ctx.deleted) == 2
    assert (sorted(uv.rglob("*")) == before) is dry and shared.exists()
