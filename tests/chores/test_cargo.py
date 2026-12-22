import importlib.util
import os
import subprocess
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import CHORES, home_env, run_chore, simulate_now
from hookfixtures import put, snapshot, without

from housekeeping.errors import Errors
from housekeeping.inuse import InUseUnknown

# Read at import: the autouse fixture drops every HOUSEKEEPING_ variable before a test runs.
TEST_CARGO = os.environ.get("HOUSEKEEPING_TEST_CARGO")
STATE = (".global-cache", ".package-cache", ".package-cache-mutate")  # cargo creates them
ARGS = ["-Zgc", "clean", "gc", "--max-download-age=2days"]


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    return time.time()


def seed(cargo_home, *, without=None):
    """A cargo home that cargo used before: its database and its two lock files exist."""
    cargo_home.mkdir(parents=True, exist_ok=True)
    for name in STATE:
        if name != without:
            (cargo_home / name).write_text("")
    return cargo_home


def fake_cargo(tmp_path, code=0, stderr=""):
    """A script that records its arguments and RUSTC_BOOTSTRAP in `cargo-args` and `cargo-env`."""
    script = tmp_path / "bin" / "cargo"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        printf '%s\\n' "$@" >> '{tmp_path}/cargo-args'
        printf '%s\\n' "$RUSTC_BOOTSTRAP" >> '{tmp_path}/cargo-env'
        echo '{stderr}' >&2
        exit {code}
        """)
    )
    script.chmod(0o755)
    return script


def chore(home, at, *, exe, env=None):
    section = {"executable": str(exe)}
    return run_chore(
        "cargo", home, {"chores": {"cargo": section}}, {**simulate_now(at), **(env or {})}
    )


def calls(tmp_path):
    path = tmp_path / "cargo-args"
    return path.read_text().splitlines() if path.exists() else []


@pytest.mark.posix
@pytest.mark.parametrize("dry", [False, True])
def test_cargo_command_and_dry_run(home, tmp_path, now, dry):
    cargo_home = seed(tmp_path / "cargo-home")
    exe = fake_cargo(tmp_path, stderr="Removed 3 files")
    env = {"CARGO_HOME": str(cargo_home), **({"HOUSEKEEPING_DRY_RUN": "1"} if dry else {})}
    result = chore(home, now, exe=exe, env=env)
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ARGS + (["--dry-run"] if dry else [])
    assert (tmp_path / "cargo-env").read_text() == "1\n"
    assert "Removed 3 files" in result.stderr


@pytest.mark.posix
def test_cargo_default_home_is_dot_cargo(home, tmp_path, now):
    seed(home / ".cargo")
    result = chore(home, now, exe=fake_cargo(tmp_path))
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ARGS


@pytest.mark.posix
def test_cargo_empty_cargo_home_counts_as_unset(home, tmp_path, now):
    seed(home / ".cargo")
    result = chore(home, now, exe=fake_cargo(tmp_path), env={"CARGO_HOME": ""})
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ARGS


@pytest.mark.posix
@pytest.mark.parametrize("where", ["env", "default"])
def test_cargo_missing_home_does_nothing(home, tmp_path, now, where):
    missing = tmp_path / "nope" if where == "env" else home / ".cargo"
    env = {"CARGO_HOME": str(missing)} if where == "env" else None
    result = chore(home, now, exe=fake_cargo(tmp_path), env=env)
    assert result.returncode == 0, result.stderr
    assert f"not present: {missing}" in result.stderr
    assert calls(tmp_path) == []
    assert not missing.exists()


@pytest.mark.posix
@pytest.mark.parametrize("missing", STATE)
def test_cargo_dry_run_without_cargo_state_does_nothing(home, tmp_path, now, missing):
    """cargo makes a missing database or lock file also in a dry run, so the chore waits for it."""
    cargo_home = seed(tmp_path / "cargo-home", without=missing)
    exe = fake_cargo(tmp_path)
    env = {"CARGO_HOME": str(cargo_home), "HOUSEKEEPING_DRY_RUN": "1"}
    result = chore(home, now, exe=exe, env=env)
    assert result.returncode == 0, result.stderr
    assert f"not present: {cargo_home / missing}" in result.stderr
    assert calls(tmp_path) == []
    assert not (cargo_home / missing).exists()


@pytest.mark.posix
@pytest.mark.parametrize("missing", [*((name,) for name in STATE), STATE])
def test_cargo_real_run_without_cargo_state_runs_cargo(home, tmp_path, now, missing):
    """A real run needs no state files: cargo makes its own."""
    cargo_home = seed(tmp_path / "cargo-home")
    for name in missing:
        (cargo_home / name).unlink()
    result = chore(home, now, exe=fake_cargo(tmp_path), env={"CARGO_HOME": str(cargo_home)})
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ARGS
    assert "not present" not in result.stderr


@pytest.mark.posix
def test_cargo_dangling_home_symlink_is_not_present(home, tmp_path, now):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "gone")
    result = chore(home, now, exe=fake_cargo(tmp_path), env={"CARGO_HOME": str(link)})
    assert result.returncode == 0, result.stderr
    assert f"not present: {tmp_path / 'gone'}" in result.stderr
    assert calls(tmp_path) == []


@pytest.mark.posix
@pytest.mark.parametrize("dry", [False, True], ids=["real", "dry"])
def test_cargo_symlinked_home_is_followed(home, tmp_path, now, dry):
    real = seed(tmp_path / "real-cargo-home")
    link = tmp_path / "link"
    link.symlink_to(real)
    env = {"CARGO_HOME": str(link), **({"HOUSEKEEPING_DRY_RUN": "1"} if dry else {})}
    result = chore(home, now, exe=fake_cargo(tmp_path), env=env)
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ARGS + (["--dry-run"] if dry else [])
    assert f"{link} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr


@pytest.mark.posix
@pytest.mark.parametrize("present", [False, True])
def test_cargo_dry_run_changes_nothing(home, tmp_path, now, present):
    """Whether cargo runs or not, a dry run changes nothing in the home or in the cargo home."""
    cargo_home = home / ".cargo"
    if present:
        seed(cargo_home)
        put(cargo_home, "registry", "cache", "index", "foo-1.0.0.crate")
    exe = fake_cargo(tmp_path)
    before = without(home, snapshot(home), ".config")  # the test setup owns `.config`
    result = chore(home, now, exe=exe, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert without(home, snapshot(home), ".config") == before
    assert calls(tmp_path) == (ARGS + ["--dry-run"] if present else [])


@pytest.mark.posix
@pytest.mark.parametrize("value", ["relative/path", "~/cargo"])
def test_cargo_relative_home_is_an_error(home, tmp_path, now, value):
    result = chore(home, now, exe=fake_cargo(tmp_path), env={"CARGO_HOME": value})
    assert result.returncode == 1
    assert calls(tmp_path) == []


@pytest.mark.posix
def test_cargo_home_that_is_a_file_is_an_error(home, tmp_path, now):
    path = put(tmp_path, "file")
    result = chore(home, now, exe=fake_cargo(tmp_path), env={"CARGO_HOME": str(path)})
    assert result.returncode == 1
    assert calls(tmp_path) == []


@pytest.mark.posix
def test_cargo_failure_is_an_error(home, tmp_path, now):
    seed(home / ".cargo")
    result = chore(home, now, exe=fake_cargo(tmp_path, code=3, stderr="boom"))
    assert result.returncode == 1
    assert "boom" in result.stderr


def test_cargo_missing_tool_is_an_error(home, tmp_path, now):
    seed(home / ".cargo")
    assert chore(home, now, exe=tmp_path / "nope").returncode == 1


def load_chore():
    spec = importlib.util.spec_from_file_location("cargo_chore", CHORES / "cargo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "fault", [pytest.param("unreadable", marks=pytest.mark.posix), "wrong kind"]
)
def test_cargo_path_that_cannot_be_checked_is_counted_once_per_path(tmp_path, fault, capsys):
    outer = tmp_path / "outer"
    path = outer / "state"
    path.mkdir(parents=True)
    errors = Errors(announce=True)
    ctx = SimpleNamespace(errors=errors, fail=errors.add)
    ctx.fail("an earlier read failed", path)
    if fault == "unreadable":
        outer.chmod(0o000)
    try:
        assert load_chore().exists(ctx, path, directory=fault == "unreadable") is False
    finally:
        outer.chmod(0o700)
    assert errors == ["an earlier read failed"]
    expected = "Permission denied" if fault == "unreadable" else "is not a file"
    assert expected in capsys.readouterr().err  # the different failure is not hidden


@pytest.mark.posix
def test_cargo_not_run_when_in_use_check_is_unknown(home, tmp_path, monkeypatch):
    """cargo deletes by itself, so the chore cannot keep a unit. It keeps all of them."""

    def unknown():
        raise InUseUnknown("test")

    monkeypatch.setattr("housekeeping.reap.used_paths", unknown)
    seed(home / ".cargo")
    exe = fake_cargo(tmp_path)
    config = home / ".config" / "housekeeping" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(f"chores:\n  cargo:\n    executable: {exe}\n")
    with pytest.raises(SystemExit) as stop:
        load_chore().main()
    assert stop.value.code == 1
    assert calls(tmp_path) == []


# Real cargo -----


def real_cargo():
    """The cargo binary of the toolchain, never the rustup proxy."""
    assert TEST_CARGO, "Set HOUSEKEEPING_TEST_CARGO to the cargo binary of a toolchain."
    return Path(TEST_CARGO)


@pytest.mark.cargo
@pytest.mark.posix
def test_cargo_chore_dry_run_real(home, tmp_path, now):
    """The chore runs the real cargo with a private CARGO_HOME and RUSTUP_HOME and no network."""
    exe = real_cargo()
    cargo_home = tmp_path / "cargo-home"
    crate = put(
        cargo_home, "registry", "cache", "index.crates.io-0000000000000000", "foo-1.0.0.crate"
    )
    env = {
        **home_env(home),
        "CARGO_HOME": str(cargo_home),
        "RUSTUP_HOME": str(tmp_path / "rustup-home"),
        "CARGO_NET_OFFLINE": "true",
        "PATH": "/usr/bin:/bin",  # no ~/.cargo/bin, so no rustup proxy
    }

    def cargo(*args):
        return subprocess.run(
            [exe, *args], env={**env, "RUSTC_BOOTSTRAP": "1"}, check=True, capture_output=True,
            text=True, timeout=300,  # failure bound: a hung cargo fails the test
        )  # fmt: skip

    print(cargo("--version").stdout.strip())

    # A cargo home that cargo never used: the dry run must not make cargo create its state.
    untouched = snapshot(cargo_home)
    result = chore(home, now, exe=exe, env={**env, "HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert f"not present: {cargo_home / '.global-cache'}" in result.stderr
    assert snapshot(cargo_home) == untouched

    # A cargo home that cargo used: the dry run changes nothing and cargo reports its plan.
    # Cargo's dry run reads its database, so under relatime its atime may move.
    def unchanged(cargo_home):
        found = snapshot(cargo_home)
        database = str(cargo_home / ".global-cache")
        found[database] = found[database][:-1]
        return found

    cargo("-Zgc", "clean", "gc", "--max-download-age=2days")  # cargo makes its state here
    used = unchanged(cargo_home)
    result = chore(home, now, exe=exe, env={**env, "HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert "no files deleted due to --dry-run" in result.stderr
    assert crate.exists()
    assert unchanged(cargo_home) == used

    # A real night on a cargo home without state: cargo runs and makes its own state.
    fresh = tmp_path / "fresh-cargo-home"
    kept = put(fresh, "registry", "cache", "index.crates.io-0000000000000000", "bar-1.0.0.crate")
    result = chore(home, now, exe=exe, env={**env, "CARGO_HOME": str(fresh)})
    assert result.returncode == 0, result.stderr
    assert all((fresh / name).is_file() for name in STATE)
    assert kept.exists()  # younger than 2 days
