import errno
import os
import subprocess
import sys

import pytest
from conftest import WINDOWS

from housekeeping.platform import try_lock

_HOLDER = """
import pathlib, sys
sys.path.insert(0, sys.argv[2])
from conftest import hold_lock
with hold_lock(pathlib.Path(sys.argv[1])):
    print("x", end="", flush=True)
    sys.stdin.read()
"""


def test_busy_lock_returns_false(tmp_path):
    path = tmp_path / "lock"
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path), os.path.dirname(__file__)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.read(1) == b"x"
        with try_lock(path) as got:
            assert got is False
    finally:
        child.stdin.close()
        child.wait()
        child.stdout.close()
    with try_lock(path) as got:
        assert got is True


def test_free_lock(tmp_path):
    path = tmp_path / "lock"
    with try_lock(path) as got:
        assert got is True
    assert path.exists()


@pytest.mark.parametrize("create", [True, False])
def test_missing_parent_yields_true_and_creates_nothing(tmp_path, create):
    path = tmp_path / "absent" / "lock"
    with try_lock(path, create=create) as got:
        assert got is True
    assert not path.parent.exists()


@pytest.mark.parametrize("create", [True, False])
def test_parent_that_is_a_regular_file_yields_true_like_a_missing_parent(tmp_path, create):
    parent = tmp_path / "file"
    parent.write_text("x")
    with try_lock(parent / "lock", create=create) as got:
        assert got is True
    assert parent.read_text() == "x"


def test_missing_file_without_create_creates_nothing(tmp_path):
    path = tmp_path / "lock"
    with try_lock(path, create=False) as got:
        assert got is True
    assert not path.exists()


@pytest.mark.posix
@pytest.mark.parametrize("code", [errno.EAGAIN, errno.EACCES])  # EWOULDBLOCK == EAGAIN
def test_contention_errors_yield_false(tmp_path, monkeypatch, code):
    def fail(*args):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr("fcntl.flock", fail)
    with try_lock(tmp_path / "lock") as got:
        assert got is False


@pytest.mark.posix
def test_unexpected_lock_error_propagates(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr("fcntl.flock", fail)
    with pytest.raises(OSError) as info, try_lock(tmp_path / "lock"):
        pass
    assert info.value.errno == errno.EIO


def test_unexpected_open_error_propagates(tmp_path):
    with pytest.raises(OSError) as info, try_lock(tmp_path):
        pass
    assert info.value.errno == (errno.EACCES if WINDOWS else errno.EISDIR)


def test_body_error_propagates(tmp_path):
    with pytest.raises(FileNotFoundError), try_lock(tmp_path / "lock"):
        raise FileNotFoundError
