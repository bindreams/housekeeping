import errno
import os
import stat
from types import SimpleNamespace

import pytest

from housekeeping.errors import Errors
from housekeeping.units import Guard, Unreadable, at_depth, warn_symlink


def make_ctx():
    errors = Errors()
    return SimpleNamespace(errors=errors, fail=errors.add)


def fail_lstat(monkeypatch, code, only=None):
    """Make os.lstat fail with `code` for `only` (a path) or for every path."""
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if only is None or os.fspath(path) == os.fspath(only):
            raise OSError(code, os.strerror(code), os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)


def test_kind_of_a_directory_and_a_file(tmp_path):
    (tmp_path / "d").mkdir()
    (tmp_path / "f").write_text("x")
    guard = Guard(make_ctx())
    assert guard.kind(tmp_path / "d") == stat.S_IFDIR
    assert guard.kind(tmp_path / "f") == stat.S_IFREG


def test_a_missing_path_is_none_without_a_word(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    ctx = make_ctx()
    guard = Guard(ctx)
    assert guard.kind(tmp_path / "missing") is None
    assert guard.kind(tmp_path / "f" / "below-a-file") is None  # ENOTDIR
    assert guard.real_dir(tmp_path / "missing", "x") is None
    assert guard.real_dir(tmp_path / "f", "x") is None
    assert capsys.readouterr().err == "" and ctx.errors == []


def test_a_symlink_is_none_and_warned_once_per_run(tmp_path, capsys):
    (tmp_path / "target").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "target")
    ctx = make_ctx()
    guard = Guard(ctx)
    for _ in range(3):
        assert guard.kind(tmp_path / "link") is None
        assert guard.real_dir(tmp_path, "link") is None
    err = capsys.readouterr().err
    assert err.count(f"WARNING: {tmp_path / 'link'} is a symlink, so the chore skips it") == 1
    assert err.count("WARNING") == 1 and ctx.errors == []


def test_two_guards_in_one_run_report_a_symlink_once(tmp_path, capsys):
    (tmp_path / "link").symlink_to(tmp_path)
    Guard(make_ctx()).kind(tmp_path / "link")
    Guard(make_ctx()).kind(tmp_path / "link")
    assert capsys.readouterr().err.count("WARNING") == 1


def test_two_guards_in_one_run_report_an_error_once(tmp_path, monkeypatch):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    ctx = make_ctx()
    Guard(ctx).mode(path)
    with pytest.raises(Unreadable):
        Guard(ctx, raises=True).mode(path)
    assert len(ctx.errors) == 1


@pytest.mark.parametrize("guard_first", [True, False])
def test_a_path_warned_by_a_guard_and_by_at_depth_appears_once(tmp_path, capsys, guard_first):
    (tmp_path / "unit" / "sub").mkdir(parents=True)
    link = tmp_path / "unit" / "sub" / "link"
    link.symlink_to(tmp_path)
    if guard_first:
        Guard(make_ctx()).kind(link)
    at_depth(tmp_path, 3)
    if not guard_first:
        Guard(make_ctx()).kind(link)
    assert capsys.readouterr().err.count(f"WARNING: {link} is a symlink") == 1


def test_mode_shows_a_symlink_without_a_warning(tmp_path, capsys):
    (tmp_path / "link").symlink_to(tmp_path / "missing")
    guard = Guard(make_ctx())
    assert stat.S_ISLNK(guard.mode(tmp_path / "link"))
    assert guard.mode(tmp_path / "missing") is None
    assert capsys.readouterr().err == ""


def test_real_dir_returns_the_path_below_real_directories(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    guard = Guard(make_ctx())
    assert guard.real_dir(tmp_path) == tmp_path
    assert guard.real_dir(tmp_path, "a", "b") == tmp_path / "a" / "b"


def test_real_dir_of_a_file_is_none(tmp_path):
    (tmp_path / "f").write_text("x")
    assert Guard(make_ctx()).real_dir(tmp_path, "f") is None


@pytest.mark.parametrize("where", ["base", "middle", "last"])
def test_real_dir_stops_at_a_symlink_part(tmp_path, capsys, where):
    (tmp_path / "elsewhere" / "b").mkdir(parents=True)
    if where == "base":
        (tmp_path / "base").symlink_to(tmp_path / "elsewhere")
        parts = tmp_path / "base", ("b",)
    elif where == "middle":
        (tmp_path / "base").mkdir()
        (tmp_path / "base" / "a").symlink_to(tmp_path / "elsewhere")
        parts = tmp_path / "base", ("a", "b")
    else:
        (tmp_path / "base").mkdir()
        (tmp_path / "base" / "a").symlink_to(tmp_path / "elsewhere" / "b")
        parts = tmp_path / "base", ("a",)
    guard = Guard(make_ctx())
    assert guard.real_dir(parts[0], *parts[1]) is None
    assert capsys.readouterr().err.count("is a symlink, so the chore skips it") == 1


def test_another_error_is_reported_once_through_fail_and_is_none(tmp_path, monkeypatch, capsys):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    ctx = make_ctx()
    guard = Guard(ctx)
    assert guard.kind(path) is None
    assert guard.mode(path) is None
    assert guard.real_dir(path) is None
    assert len(ctx.errors) == 1 and str(path) in ctx.errors[0] and "Input/output" in ctx.errors[0]


def test_an_error_below_the_base_names_the_failing_part(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    fail_lstat(monkeypatch, errno.EACCES, only=tmp_path / "a" / "b")
    ctx = make_ctx()
    assert Guard(ctx).real_dir(tmp_path, "a", "b", "c") is None
    assert len(ctx.errors) == 1 and str(tmp_path / "a" / "b") in ctx.errors[0]


@pytest.mark.parametrize("code", [errno.ENAMETOOLONG, errno.ELOOP])
def test_foreign_path_that_the_os_cannot_look_up_is_none_with_a_debug_line(
    tmp_path, monkeypatch, capsys, code
):
    fail_lstat(monkeypatch, code)
    ctx = make_ctx()
    guard = Guard(ctx)
    assert guard.mode(tmp_path / "x", foreign=True) is None
    err = capsys.readouterr().err
    assert err.count("DEBUG:") == 1 and str(tmp_path / "x") in err
    assert ctx.errors == [] and "ERROR" not in err


@pytest.mark.parametrize("code", [errno.ENAMETOOLONG, errno.ELOOP])
def test_the_same_errors_on_an_own_path_are_errors(tmp_path, monkeypatch, code):
    fail_lstat(monkeypatch, code)
    ctx = make_ctx()
    assert Guard(ctx).mode(tmp_path / "x") is None
    assert len(ctx.errors) == 1


def test_foreign_path_with_another_error_is_still_an_error(tmp_path, monkeypatch):
    fail_lstat(monkeypatch, errno.EIO)
    ctx = make_ctx()
    assert Guard(ctx).mode(tmp_path / "x", foreign=True) is None
    assert len(ctx.errors) == 1


def test_an_unknown_state_raises_when_the_guard_asks_for_it(tmp_path, monkeypatch):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    ctx = make_ctx()
    guard = Guard(ctx, raises=True)
    for call in (guard.kind, guard.mode, lambda p: guard.real_dir(p)):
        with pytest.raises(Unreadable):
            call(path)
    assert len(ctx.errors) == 1  # reported once, raised each time


def test_one_call_can_ask_for_a_raise_on_a_guard_that_does_not(tmp_path, monkeypatch):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    ctx = make_ctx()
    guard = Guard(ctx)
    with pytest.raises(Unreadable):
        guard.mode(path, raises=True)
    assert guard.mode(path) is None  # the guard itself still returns None
    assert len(ctx.errors) == 1


def test_a_raising_call_returns_the_mode_of_a_symlink_and_none_for_a_missing_path(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path)
    guard = Guard(make_ctx())
    assert stat.S_ISLNK(guard.mode(tmp_path / "link", raises=True))
    assert guard.mode(tmp_path / "missing", raises=True) is None


def test_a_raising_guard_still_returns_none_for_missing_and_symlink(tmp_path, capsys):
    (tmp_path / "link").symlink_to(tmp_path)
    guard = Guard(make_ctx(), raises=True)
    assert guard.kind(tmp_path / "missing") is None
    assert guard.kind(tmp_path / "link") is None
    assert guard.real_dir(tmp_path, "link") is None
    assert capsys.readouterr().err.count("WARNING") == 1


@pytest.mark.parametrize("code", [errno.ENAMETOOLONG, errno.ELOOP])
def test_a_raising_guard_gives_none_for_a_foreign_path_that_cannot_be_looked_up(
    tmp_path, monkeypatch, code
):
    fail_lstat(monkeypatch, code)
    assert Guard(make_ctx(), raises=True).mode(tmp_path / "x", foreign=True) is None


# dir_or_missing and warn_symlink -----


def test_dir_or_missing_is_true_for_a_directory_and_for_a_missing_path(tmp_path, capsys):
    (tmp_path / "d").mkdir()
    (tmp_path / "f").write_text("x")
    ctx = make_ctx()
    guard = Guard(ctx)
    assert guard.dir_or_missing(tmp_path / "d") is True
    assert guard.dir_or_missing(tmp_path / "missing") is True
    assert guard.dir_or_missing(tmp_path / "f" / "below-a-file") is True  # ENOTDIR
    assert capsys.readouterr().err == "" and ctx.errors == []


def test_dir_or_missing_is_false_for_another_kind_without_a_word(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    ctx = make_ctx()
    assert Guard(ctx).dir_or_missing(tmp_path / "f") is False
    assert capsys.readouterr().err == "" and ctx.errors == []


def test_dir_or_missing_is_false_for_a_symlink_and_warns_once(tmp_path, capsys):
    (tmp_path / "link").symlink_to(tmp_path)
    guard = Guard(make_ctx())
    assert guard.dir_or_missing(tmp_path / "link") is False
    assert guard.dir_or_missing(tmp_path / "link") is False
    assert capsys.readouterr().err.count("is a symlink, so the chore skips it") == 1


def test_dir_or_missing_is_false_for_an_error_and_reports_it_once(tmp_path, monkeypatch):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    ctx = make_ctx()
    guard = Guard(ctx)
    assert guard.dir_or_missing(path) is False
    assert guard.dir_or_missing(path) is False
    assert len(ctx.errors) == 1 and str(path) in ctx.errors[0]


def test_dir_or_missing_raises_when_the_guard_asks_for_it(tmp_path, monkeypatch):
    path = tmp_path / "x"
    fail_lstat(monkeypatch, errno.EIO, only=path)
    with pytest.raises(Unreadable):
        Guard(make_ctx(), raises=True).dir_or_missing(path)


def test_warn_symlink_warns_once_and_shares_its_record_with_kind(tmp_path, capsys):
    (tmp_path / "link").symlink_to(tmp_path)
    guard = Guard(make_ctx())
    warn_symlink(tmp_path / "link")
    warn_symlink(tmp_path / "link")
    assert guard.kind(tmp_path / "link") is None
    err = capsys.readouterr().err
    assert err.count(f"WARNING: {tmp_path / 'link'} is a symlink, so the chore skips it") == 1


# One report for each failing path -----


@pytest.mark.posix
@pytest.mark.parametrize("guard_first", [True, False])
def test_a_failure_reported_by_a_guard_and_by_at_depth_appears_once(
    tmp_path, monkeypatch, guard_first
):
    (tmp_path / "shut").mkdir()
    ctx = make_ctx()
    errors = ctx.errors

    def walk():
        at_depth(tmp_path / "shut", 1, errors=errors)

    def guard():
        fail_lstat(monkeypatch, errno.EIO, only=tmp_path / "shut")
        Guard(ctx).mode(tmp_path / "shut")

    (tmp_path / "shut").chmod(0)
    try:
        for step in (guard, walk) if guard_first else (walk, guard):
            step()
    finally:
        (tmp_path / "shut").chmod(0o755)
    assert len(errors) == 1


def test_a_warned_symlink_does_not_hide_a_failure_on_the_same_path(tmp_path, monkeypatch):
    path = tmp_path / "x"
    path.symlink_to(tmp_path)
    ctx = make_ctx()
    assert Guard(ctx).kind(path) is None
    fail_lstat(monkeypatch, errno.EIO, only=path)
    assert Guard(ctx).mode(path) is None
    assert len(ctx.errors) == 1
