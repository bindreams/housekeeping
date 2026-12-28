import tomllib
from importlib.metadata import version
from pathlib import Path

import housekeeping

ROOT = Path(__file__).parents[1]


def declared(pyproject):
    return tomllib.loads(pyproject.read_text())["project"]["version"]


def test_version_matches_pyproject():
    assert housekeeping.__version__ == declared(ROOT / "pyproject.toml")


def test_the_runner_has_the_version_of_the_library():
    """A release checks only the version of the library."""
    assert declared(ROOT / "runner" / "pyproject.toml") == declared(ROOT / "pyproject.toml")
    assert version("housekeeping-runner") == housekeeping.__version__
