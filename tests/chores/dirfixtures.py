"""Helpers for the directory-only chore tests: huggingface, bazelisk, diffoci, cargo-xwin and
vscode-cpptools."""

import importlib.util
import json
import os

from conftest import CHORES, run_chore, simulate_now, stamp

from housekeeping import config
from housekeeping.state import VERSION

DAY = 86400


def load_chore(name):
    """The chore file as a module, for its pure functions."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), CHORES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def chore(name, home, at, *, root=None, settings=None, env=None):
    """Run the chore. `root` is the config key of the same name."""
    section = dict(settings or {})
    if root is not None:
        section["root"] = str(root)
    document = {"chores": {name: section}} if section else None
    return run_chore(name, home, document, {**simulate_now(at), **(env or {})})


def two_nights(name, home, now, *fresh, **kw):
    """Run on night one, mark each `fresh` path as used on night three, run again.

    Return the result of night three.
    """
    first = chore(name, home, now, **kw)
    assert first.returncode == 0, first.stderr
    for path in fresh:
        stamp_tree(path, now + 3 * DAY)
    result = chore(name, home, now + 3 * DAY, **kw)
    assert result.returncode == 0, result.stderr
    return result


def make_dir(path, name="data"):
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("x")
    return path


def make_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


def stamp_tree(path, at):
    if path.is_dir() and not path.is_symlink():
        for top, dirs, files in path.walk():
            for name in [*dirs, *files]:
                stamp(top / name, at)
    stamp(path, at)


def state_units(name):
    return json.loads((config.state_dir() / f"{name}.json").read_text())["units"]


def read_tree(path):
    """Give each file below `path` an atime after its mtime, as a read does.

    The chore lowers such an atime again, but only on macOS and only outside a dry run.
    """
    for top, _, files in path.walk():
        for name in files:
            info = os.lstat(top / name)
            os.utime(
                top / name, ns=(info.st_mtime_ns + 10**9, info.st_mtime_ns), follow_symlinks=False
            )


def snapshot(home):
    """Names, sizes and times of the tree. The state directory gets no atime: the chore reads it.

    `.config` is left out: the chore run writes the config file there.
    """
    seen = {}
    for top, dirs, files in home.walk():
        if top == home:
            dirs[:] = [name for name in dirs if name != ".config"]
        for entry in [*dirs, *files]:
            path = top / entry
            info = os.lstat(path)
            state = ".local/state" in path.as_posix()
            atime = None if state or not path.is_file() else info.st_atime_ns
            seen[str(path)] = (info.st_mtime_ns, info.st_size, atime)
    return seen


def dry_run_changes_nothing(name, home, now, units, *, root=None, env=None):
    """A dry run on night three. Nothing in `home` and no state may change.

    The state is seeded by hand: each of `units` was last used long ago. The snapshot comes before
    any chore run, so a dry run that lowers an atime, makes a lock file or saves the state shows.
    """
    state = config.state_dir() / f"{name}.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    old = now - 100 * DAY
    state.write_text(
        json.dumps({"version": VERSION, "units": {str(unit): old for unit in units}, "extras": {}})
    )
    for unit in units:
        read_tree(unit)
    before_state, before = state.read_text(), snapshot(home)
    dry = {"HOUSEKEEPING_DRY_RUN": "1"}
    result = chore(name, home, now + 3 * DAY, root=root, env={**(env or {}), **dry})
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("would delete") == len(units), result.stderr
    assert state.read_text() == before_state
    assert snapshot(home) == before
