import json

import pytest

from housekeeping.state import State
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
