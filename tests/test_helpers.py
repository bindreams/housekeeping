import conftest
from ruamel.yaml import YAML


def test_run_chore_runs_with_exactly_the_given_environment(tmp_path, monkeypatch):
    (tmp_path / "probe.py").write_text(
        "import os, sys\n"
        "print('LEAK' in os.environ, os.environ.get('X'), os.environ['HOME'])\n"
        "print(open(os.path.expanduser('~/.config/housekeeping/config.yaml')).read())\n"
    )
    monkeypatch.setattr(conftest, "CHORES", tmp_path)
    monkeypatch.setenv("LEAK", "1")
    home = tmp_path / "fake"
    result = conftest.run_chore("probe", home, config={"log": {"path": None}}, env={"X": "1"})
    assert result.returncode == 0
    assert f"False 1 {home}" in result.stdout
    written = YAML().load(home / ".config" / "housekeeping" / "config.yaml")
    assert written == {"log": {"path": None}}
    assert conftest.simulate_now(5) == {"HOUSEKEEPING_NOW": "5"}


def test_stamp_sets_both_times(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    conftest.stamp(f, 1000)
    assert (f.stat().st_atime, f.stat().st_mtime) == (1000, 1000)
