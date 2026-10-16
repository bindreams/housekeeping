import tomllib
from datetime import timedelta
from pathlib import Path

import housekeeping


def test_version_matches_pyproject():
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    expected = tomllib.loads(pyproject.read_text())["project"]["version"]
    assert housekeeping.__version__ == expected


def test_retention_values():
    assert housekeeping.TRACKED == timedelta(days=2)
    assert housekeeping.UNTRACKED == timedelta(days=14)
    assert housekeeping.RESCUE == timedelta(days=90)
