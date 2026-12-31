import subprocess
import sys
import textwrap

import pytest

from housekeeping_runner.rotate import rotate


def _files(directory, names):
    directory.mkdir(exist_ok=True)
    for name in names:
        (directory / name).write_text(name)


def test_rotation_removes_files_above_a_lowered_count(tmp_path):
    log = tmp_path / "logs" / "h.log"
    _files(log.parent, ["h.log", "h.log.1", "h.log.2", "h.log.3", "h.log.4", "h.log.7", "h.log.x"])
    assert rotate(log, 2) is None
    assert sorted(path.name for path in log.parent.iterdir()) == [
        "h.log.1",
        "h.log.2",
        "h.log.x",
    ]
    assert (log.parent / "h.log.1").read_text() == "h.log"
    assert (log.parent / "h.log.2").read_text() == "h.log.1"


def test_count_zero_truncates_and_removes_every_rotated_file(tmp_path):
    log = tmp_path / "logs" / "h.log"
    _files(log.parent, ["h.log", "h.log.1", "h.log.3"])
    assert rotate(log, 0) is None
    assert sorted(path.name for path in log.parent.iterdir()) == ["h.log"]
    assert log.read_text() == ""


def test_rotation_shifts_only_existing_files_below_count(tmp_path):
    log = tmp_path / "logs" / "h.log"
    _files(log.parent, ["h.log", "h.log.1", "h.log.3", "h.log.5", "h.log.01", "h.log.x"])
    assert rotate(log, 5) is None
    assert {path.name: path.read_text() for path in log.parent.iterdir()} == {
        "h.log.1": "h.log",
        "h.log.2": "h.log.1",
        "h.log.4": "h.log.3",
        "h.log.5": "h.log.5",
        "h.log.01": "h.log.01",
        "h.log.x": "h.log.x",
    }


_HUGE = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from housekeeping_runner.rotate import rotate
    sys.exit(0 if rotate(Path(sys.argv[1]), int(sys.argv[2])) is None else 1)
    """
)


@pytest.mark.parametrize("count", [10**12, 10**400], ids=["10e12", "10e400"])
def test_huge_count_rotates_like_a_small_one(tmp_path, count):
    log = tmp_path / "logs" / "h.log"
    _files(log.parent, ["h.log", "h.log.1", "h.log.2"])
    # A rotation that loops `count` times never ends; the child gets a failure bound.
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", _HUGE, str(log), str(count)], check=False, timeout=60
        )
    except subprocess.TimeoutExpired:
        pytest.fail("rotation did not finish: its work depends on count")
    assert result.returncode == 0
    assert {path.name: path.read_text() for path in log.parent.iterdir()} == {
        "h.log.1": "h.log",
        "h.log.2": "h.log.1",
        "h.log.3": "h.log.2",
    }
