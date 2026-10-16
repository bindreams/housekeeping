import errno
import os
import subprocess
import sys
import textwrap

import pytest

from housekeeping import files
from housekeeping.files import read_foreign

LIMIT = 1024


def test_reads_text(tmp_path):
    path = tmp_path / "f"
    path.write_text("héllo\n")
    assert read_foreign(path, LIMIT) == "héllo\n"


def test_invalid_utf8_is_replaced(tmp_path, capsys):
    path = tmp_path / "f"
    path.write_bytes(b"a\xffb")
    assert read_foreign(path, LIMIT) == "a�b"


def test_missing_file_is_debug(tmp_path, capsys):
    assert read_foreign(tmp_path / "none", LIMIT) is None
    err = capsys.readouterr().err
    assert err.startswith("DEBUG:") and str(tmp_path / "none") in err


def test_directory_is_warning(tmp_path, capsys):
    assert read_foreign(tmp_path, LIMIT) is None
    assert capsys.readouterr().err.startswith("WARNING:")


def test_fifo_returns_none_without_hanging(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    code = textwrap.dedent(f"""
        from pathlib import Path
        from housekeeping.files import read_foreign
        assert read_foreign(Path({str(fifo)!r}), 1024) is None
    """)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False
    )  # failure bound: a read of the FIFO would block forever
    assert result.returncode == 0, result.stderr
    assert "WARNING:" in result.stderr and str(fifo) in result.stderr


def test_device_symlink_returns_none(tmp_path, capsys):
    link = tmp_path / "link"
    link.symlink_to("/dev/null")
    assert read_foreign(link, LIMIT) is None
    err = capsys.readouterr().err
    assert err.startswith("WARNING:") and str(link) in err


def test_read_keeps_the_atime(tmp_path):
    path = tmp_path / "f"
    path.write_text("x")
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(path).st_atime_ns
    assert read_foreign(path, LIMIT) == "x"
    assert os.stat(path).st_atime_ns == before
    assert os.stat(path).st_mtime_ns == 1_500_000_000_000_000_000


def test_read_through_symlink_keeps_the_target_atime(tmp_path):
    target = tmp_path / "t"
    target.write_text("x")
    os.utime(target, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    link = tmp_path / "l"
    link.symlink_to(target)
    before = os.stat(target).st_atime_ns
    assert read_foreign(link, LIMIT) == "x"
    assert os.stat(target).st_atime_ns == before


def test_unreadable_file_is_warning(tmp_path, capsys):
    path = tmp_path / "f"
    path.write_text("x")
    path.chmod(0)
    assert read_foreign(path, LIMIT) is None
    err = capsys.readouterr().err
    assert err.startswith("WARNING:") and f"{path} cannot be read" in err


def test_file_at_the_limit_is_read(tmp_path):
    path = tmp_path / "f"
    path.write_text("a" * LIMIT)
    assert read_foreign(path, LIMIT) == "a" * LIMIT


def test_file_over_the_limit_is_warning(tmp_path, capsys):
    path = tmp_path / "f"
    path.write_text("a" * (LIMIT + 1))
    assert read_foreign(path, LIMIT) is None
    err = capsys.readouterr().err
    assert err.startswith("WARNING:") and f"{path} is larger than {LIMIT} bytes" in err


def test_noatime_refusal_retries_without_it(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("x")
    fake_noatime = 0x10000000
    monkeypatch.setattr(files, "_NOATIME", fake_noatime)
    real_open = os.open
    flags_seen = []

    def refuse_noatime(target, flags, *args, **kwargs):
        if target == path:
            flags_seen.append(flags)
            if flags & fake_noatime:
                raise PermissionError(errno.EPERM, "not the owner", str(target))
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(files.os, "open", refuse_noatime)
    assert read_foreign(path, LIMIT) == "x"
    assert [bool(flags & fake_noatime) for flags in flags_seen] == [True, False]


def test_noatime_is_tried_first_and_kept_when_allowed(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("x")
    fake_noatime = 0x10000000
    monkeypatch.setattr(files, "_NOATIME", fake_noatime)
    real_open = os.open
    flags_seen = []

    def accept_noatime(target, flags, *args, **kwargs):
        if target == path:
            flags_seen.append(flags)
        return real_open(target, flags & ~fake_noatime, *args, **kwargs)

    monkeypatch.setattr(files.os, "open", accept_noatime)
    assert read_foreign(path, LIMIT) == "x"
    assert len(flags_seen) == 1 and flags_seen[0] & fake_noatime


@pytest.mark.macos
def test_failed_atime_restore_is_logged_and_text_is_returned(tmp_path, monkeypatch, capsys):
    path = tmp_path / "f"
    path.write_text("x")
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))

    def refuse(fd, atime_ns):
        raise OSError(errno.EPERM, "not permitted")

    monkeypatch.setattr(files, "set_atime_fd", refuse)
    assert read_foreign(path, LIMIT) == "x"
    err = capsys.readouterr().err
    assert err.startswith("WARNING:") and f"the atime of {path} cannot be restored" in err


@pytest.mark.macos
def test_atime_is_restored_after_a_failed_read(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("x")
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(path).st_atime_ns
    real_read = os.read

    def read_then_fail(fd, count):
        real_read(fd, count)  # moves the atime
        raise OSError(errno.EIO, "read failed")

    monkeypatch.setattr(files.os, "read", read_then_fail)
    assert read_foreign(path, LIMIT) is None
    assert os.stat(path).st_atime_ns == before


@pytest.mark.macos
def test_atime_restore_follows_the_fd_not_the_path(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_text("x")
    other = tmp_path / "other"
    other.write_text("y")
    os.utime(path, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    os.utime(other, ns=(2_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(path).st_atime_ns
    other_before = os.stat(other).st_atime_ns
    real_read = os.read

    def read_then_swap(fd, count):
        data = real_read(fd, count)
        if not other.exists():
            return data
        os.rename(path, tmp_path / "orig")
        os.rename(other, path)  # the path now names another inode
        return data

    monkeypatch.setattr(files.os, "read", read_then_swap)
    assert read_foreign(path, LIMIT) == "x"
    assert os.stat(tmp_path / "orig").st_atime_ns == before
    assert os.stat(path).st_atime_ns == other_before
