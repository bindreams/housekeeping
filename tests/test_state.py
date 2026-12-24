import errno
import json
import os

import pytest
from conftest import WINDOWS

from housekeeping import platform
from housekeeping.state import State, write_atomically
from housekeeping.units import Group


def path(tmp_path):
    return tmp_path / "state" / "demo.json"


def test_record_keeps_max(tmp_path):
    state = State(path(tmp_path))
    state.record("u", 10.0)
    state.record("u", 5.0)
    assert state.last_used("u") == 10.0
    state.record("u", 20.0)
    assert state.last_used("u") == 20.0
    assert state.last_used("other") is None


def test_roundtrip_with_extras_and_group_key(tmp_path, capsys):
    first = tmp_path / "a"
    state = State(path(tmp_path))
    state.record(Group((first, tmp_path / "b")), 7.0)
    state.record(first / "x", 9.0)
    state.extras["n"] = [1, 2]
    state.save()
    loaded = State.load(path(tmp_path))
    assert loaded.last_used(first) == 7.0
    assert loaded.last_used(first / "x") == 9.0
    assert loaded.extras == {"n": [1, 2]}
    assert capsys.readouterr().err == ""


def test_unknown_state_version_loads_empty(tmp_path, capsys):
    path(tmp_path).parent.mkdir()
    path(tmp_path).write_text(json.dumps({"version": 2, "units": {"u": 1.0}}))
    state = State.load(path(tmp_path))
    assert state.last_used("u") is None
    assert capsys.readouterr().err.count("\n") == 1


def test_state_drops_unseen_units(tmp_path):
    state = State(path(tmp_path))
    state.record("old", 1.0)
    state.record("kept", 2.0)
    state.save()
    state = State.load(path(tmp_path))
    state.record("kept", 3.0)
    state.save()
    state = State.load(path(tmp_path))
    assert state.last_used("old") is None
    assert state.last_used("kept") == 3.0


def test_unreadable_state_loads_empty(tmp_path, capsys):
    target = path(tmp_path)
    target.parent.mkdir()
    for content in ("{not json", "[]", json.dumps({"version": 1, "units": {"u": "x"}})):
        target.write_text(content)
        assert State.load(target).last_used("u") is None
    assert capsys.readouterr().err.count("\n") == 3
    target.unlink()
    target.mkdir()  # a directory cannot be read as a file
    assert State.load(target).last_used("u") is None


@pytest.mark.parametrize("raw", ["9" * 400, "1e400", "-1e400", "NaN", "Infinity", "-Infinity"])
def test_non_finite_or_huge_time_loads_empty(tmp_path, capsys, raw):
    target = path(tmp_path)
    target.parent.mkdir()
    target.write_text('{"version": 1, "units": {"u": ' + raw + "}}")
    assert State.load(target).last_used("u") is None
    assert capsys.readouterr().err.count("invalid shape") == 1


def test_deeply_nested_state_loads_empty(tmp_path, capsys):
    target = path(tmp_path)
    target.parent.mkdir()
    target.write_text("[" * 200000)
    assert State.load(target).last_used("u") is None
    assert capsys.readouterr().err.count("cannot be read") == 1


def test_dry_run_save_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    state = State(path(tmp_path))
    state.record("u", 1.0)
    state.save()
    assert not path(tmp_path).parent.exists()


def test_save_leaves_no_temp_file(tmp_path):
    state = State(path(tmp_path))
    state.record("u", 1.0)
    state.save()
    state.save()
    assert [p.name for p in path(tmp_path).parent.iterdir()] == ["demo.json"]


def test_save_keeps_the_time_of_an_unseen_unit_whose_path_exists(tmp_path):
    unit = tmp_path / "cache" / "a"
    unit.mkdir(parents=True)
    state = State(path(tmp_path))
    state.record(unit, 5.0)
    state.save()
    state = State.load(path(tmp_path))  # a night when the tool's lock is held: nothing is seen
    state.save()
    assert State.load(path(tmp_path)).last_used(unit) == 5.0


def test_save_keeps_the_time_of_an_unseen_group_by_its_first_member(tmp_path):
    first = tmp_path / "a"
    first.mkdir()
    state = State(path(tmp_path))
    state.record(Group((first, tmp_path / "gone")), 5.0)
    state.save()
    state = State.load(path(tmp_path))
    state.save()
    assert State.load(path(tmp_path)).last_used(first) == 5.0


def test_save_keeps_the_time_of_an_unseen_dangling_symlink(tmp_path):
    unit = tmp_path / "link"
    unit.symlink_to(tmp_path / "nowhere")
    state = State(path(tmp_path))
    state.record(unit, 5.0)
    state.save()
    state = State.load(path(tmp_path))
    state.save()
    assert State.load(path(tmp_path)).last_used(unit) == 5.0


def test_save_drops_the_time_of_an_unseen_unit_whose_path_is_gone(tmp_path):
    unit = tmp_path / "cache" / "a"
    unit.mkdir(parents=True)
    state = State(path(tmp_path))
    state.record(unit, 5.0)
    state.save()
    unit.rmdir()
    state = State.load(path(tmp_path))
    state.save()
    assert State.load(path(tmp_path)).last_used(unit) is None


@pytest.mark.windows
def test_a_key_without_a_drive_is_no_path(tmp_path, monkeypatch):
    """Windows would look for it on the current drive. `os.path.isabs` allows it on Python 3.12."""
    monkeypatch.chdir(tmp_path)
    name = str(tmp_path)[len(tmp_path.drive) :]
    state = State(path(tmp_path))
    state.record(name, 5.0)
    state.save()
    State.load(path(tmp_path)).save()
    assert State.load(path(tmp_path)).last_used(name) is None


@pytest.mark.posix
def test_save_keeps_the_time_of_an_unseen_unit_whose_path_cannot_be_checked(tmp_path):
    parent = tmp_path / "cache"
    unit = parent / "a"
    unit.mkdir(parents=True)
    state = State(path(tmp_path))
    state.record(unit, 5.0)
    state.save()
    parent.chmod(0)  # lstat of the unit now raises PermissionError
    try:
        state = State.load(path(tmp_path))
        state.save()
    finally:
        parent.chmod(0o755)
    assert State.load(path(tmp_path)).last_used(unit) == 5.0


def test_save_keeps_the_time_of_an_unseen_unit_that_lstat_may_not_see(tmp_path, monkeypatch):
    unit = tmp_path / "cache" / "a"
    state = State(path(tmp_path))
    state.record(unit, 5.0)

    def denied(path):
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(platform, "lstat", denied)
    state.save()
    State.load(path(tmp_path)).save()
    assert State.load(path(tmp_path)).last_used(unit) == 5.0


def test_save_drops_the_time_of_an_unseen_unit_below_a_file(tmp_path):
    parent = tmp_path / "cache"
    parent.mkdir()
    unit = parent / "a"
    unit.mkdir()
    state = State(path(tmp_path))
    state.record(unit, 5.0)
    state.save()
    unit.rmdir()
    parent.rmdir()
    parent.write_text("")  # lstat of the unit now raises NotADirectoryError
    state = State.load(path(tmp_path))
    state.save()
    assert State.load(path(tmp_path)).last_used(unit) is None


def test_save_survives_keys_that_cannot_name_a_path(tmp_path):
    name_max = 255 if WINDOWS else os.pathconf(tmp_path, "PC_NAME_MAX")
    top = tmp_path.anchor
    keys = {
        "nul": f"{top}a\x00b",
        "surrogate": f"{top}a\ud800b",
        "relative": "a/b",
        "empty": "",
        "long component": top + "a" * (name_max + 1),  # no path has it
        "long component, deep": f"{tmp_path}/{'a' * (name_max + 1)}/b",
        "long component, multibyte": f"{tmp_path}/{'\u00e9' * name_max}",  # 2 bytes each
    }
    path(tmp_path).parent.mkdir()
    path(tmp_path).write_text(
        json.dumps({"version": 1, "units": {key: 5.0 for key in keys.values()}, "extras": {}})
    )
    State.load(path(tmp_path)).save()
    kept = json.loads(path(tmp_path).read_text())["units"]
    assert kept == {}


@pytest.mark.posix
def test_save_keeps_a_key_over_path_max(tmp_path):
    """lstat says ENAMETOOLONG, which says nothing about the path: a chdir makes it reachable."""
    unit = "/" + "/".join(["a"] * 3000)
    path(tmp_path).parent.mkdir()
    path(tmp_path).write_text(json.dumps({"version": 1, "units": {unit: 5.0}, "extras": {}}))
    State.load(path(tmp_path)).save()
    assert json.loads(path(tmp_path).read_text())["units"] == {unit: 5.0}


def test_a_file_whose_name_has_the_longest_length_can_be_written(tmp_path):
    file = tmp_path / ("n" * 250 + ".json")
    write_atomically(file, b"1")
    write_atomically(file, b"2")
    assert [
        (entry.name, entry.read_bytes()) for entry in tmp_path.iterdir() if entry.is_file()
    ] == [(file.name, b"2")]
