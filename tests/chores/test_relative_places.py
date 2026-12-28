"""A place that is not absolute is an error: a chore would clean below its working directory.

Each test works in a directory of its own, so a chore that is wrong finds only fake files.
"""

import os

import pytest
from conftest import WINDOWS, run_chore, simulate_now
from dirfixtures import DAY, make_dir
from test_root_override import CACHE, VSCODE

pytest_plugins = ["dirplugin"]  # the fixtures home and now

NO_DRIVE = "no drive"  # stands for the path of the working directory without its drive
RELATIVE = ["src", ".", os.path.join("..", ".."), *([NO_DRIVE] if WINDOWS else [])]


@pytest.fixture
def work(tmp_path):
    """The working directory. `../..` of it is still in the directory of the test."""
    directory = tmp_path / "work" / "a" / "b"
    directory.mkdir(parents=True)
    return directory


def spelled(value, work, tmp_path):
    """The value for the environment, and the directory that it means for a process in `work`."""
    if value == NO_DRIVE:
        value = str(work)[len(work.drive) :]
    place = (work / value).resolve()
    assert place.is_relative_to((tmp_path / "work").resolve())
    return value, place


def errors_of_two_nights(name, home, now, work, unit, env=None):
    """Run on night one and on night three, when an idle unit goes. Nothing goes, and each run
    fails. Return what the last one wrote."""
    results = [
        run_chore(name, home, env={**simulate_now(night), **(env or {})}, cwd=work)
        for night in (now, now + 3 * DAY)
    ]
    output = "".join(result.stderr for result in results)
    assert (unit / "data").exists(), output
    assert [result.returncode for result in results] == [1, 1], output
    assert "Traceback" not in output, output
    return results[-1].stderr


@pytest.mark.windows
@pytest.mark.parametrize("value", RELATIVE)
@pytest.mark.parametrize(
    ("name", "unit"), [("bazelisk", "bazelisk/downloads/sha256/mine"), ("diffoci", "diffoci/mine")]
)
def test_a_local_app_data_that_is_not_absolute(home, now, work, tmp_path, name, unit, value):
    value, place = spelled(value, work, tmp_path)
    unit = make_dir(place / unit)
    errors = errors_of_two_nights(name, home, now, work, unit, {"LOCALAPPDATA": value})
    assert "LOCALAPPDATA must be an absolute path" in errors


HOME_UNITS = {
    "bazelisk": f"{CACHE}/bazelisk/downloads/sha256/mine",
    "cargo-xwin": f"{CACHE}/cargo-xwin/mine",
    "diffoci": f"{CACHE}/diffoci/mine",
    "pre-commit": ".cache/pre-commit/repomine",
    "prek": f"{CACHE if WINDOWS else '.cache'}/prek/repos/mine",
    "vscode-cpptools": f"{VSCODE}/vscode-cpptools/mine",
}


@pytest.mark.parametrize(
    ("name", "value"),
    [*((name, "src") for name in HOME_UNITS), *(("pre-commit", value) for value in RELATIVE[1:])],
)
def test_a_home_that_is_not_absolute(now, work, tmp_path, name, value):
    """`run_chore` puts the caches of the tools, the state and the trash below this home."""
    value, place = spelled(value, work, tmp_path)
    unit = make_dir(place / HOME_UNITS[name])
    before = sorted((tmp_path / "work").rglob("*"))
    errors = errors_of_two_nights(name, value, now, work, unit)
    assert errors.count("home directory") == 1 and "absolute" in errors
    assert sorted((tmp_path / "work").rglob("*")) == before  # no state and no lock either
