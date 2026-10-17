import errno
import fcntl
import os
import subprocess
import sys

import pytest

from housekeeping.locks import try_lock

_HOLDER = """
import fcntl, os, sys
fd = os.open(sys.argv[2], os.O_RDWR | os.O_CREAT)
if sys.argv[1] == "flock":
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
else:
    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)
os.write(1, b"x")
sys.stdin.read()
"""


@pytest.mark.parametrize("kind", ["flock", "fcntl"])
def test_busy_lock_returns_false(tmp_path, kind):
    path = tmp_path / "lock"
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, kind, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout.read(1) == b"x"
        with try_lock(path, kind) as got:
            assert got is False
    finally:
        child.stdin.close()
        child.wait()
        child.stdout.close()
    with try_lock(path, kind) as got:
        assert got is True


@pytest.mark.parametrize("kind", ["flock", "fcntl"])
def test_free_lock(tmp_path, kind):
    path = tmp_path / "lock"
    with try_lock(path, kind) as got:
        assert got is True
    assert path.exists()


@pytest.mark.parametrize("create", [True, False])
def test_missing_parent_yields_true_and_creates_nothing(tmp_path, create):
    path = tmp_path / "absent" / "lock"
    with try_lock(path, "flock", create=create) as got:
        assert got is True
    assert not path.parent.exists()


@pytest.mark.parametrize("create", [True, False])
def test_parent_that_is_a_regular_file_yields_true_like_a_missing_parent(tmp_path, create):
    parent = tmp_path / "file"
    parent.write_text("x")
    with try_lock(parent / "lock", "flock", create=create) as got:
        assert got is True
    assert parent.read_text() == "x"


def test_missing_file_without_create_creates_nothing(tmp_path):
    path = tmp_path / "lock"
    with try_lock(path, "fcntl", create=False) as got:
        assert got is True
    assert not path.exists()


@pytest.mark.parametrize("code", [errno.EAGAIN, errno.EACCES])  # EWOULDBLOCK == EAGAIN
def test_contention_errors_yield_false(tmp_path, monkeypatch, code):
    def fail(*args):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "flock", fail)
    with try_lock(tmp_path / "lock", "flock") as got:
        assert got is False


def test_unexpected_lock_error_propagates(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(fcntl, "lockf", fail)
    with pytest.raises(OSError) as info, try_lock(tmp_path / "lock", "fcntl"):
        pass
    assert info.value.errno == errno.EIO


def test_unexpected_open_error_propagates(tmp_path):
    with pytest.raises(OSError) as info, try_lock(tmp_path, "flock"):
        pass
    assert info.value.errno == errno.EISDIR


def test_body_error_propagates(tmp_path):
    with pytest.raises(FileNotFoundError), try_lock(tmp_path / "lock", "flock"):
        raise FileNotFoundError
