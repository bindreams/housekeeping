from pathlib import Path

import pytest
from dirfixtures import (
    chore,
    dry_run_changes_nothing,
    load_chore,
    make_dir,
    make_file,
    state_units,
    two_nights,
)

pytest_plugins = ["dirplugin"]  # the fixtures home, now and held

CHORE = "diffoci"


def nights(home, now, *fresh, **kw):
    return two_nights(CHORE, home, now, *fresh, **kw)


@pytest.fixture
def root(home):
    return home / "diffoci-cache"


def env_of(root):
    return {"DIFFOCI_LOCAL_CACHE": str(root)}


def store(root):
    """A containerd content store with its metadata database."""
    make_file(root / "blobs" / "sha256" / "abc")
    make_file(root / "labels" / "sha256" / "abc")
    make_file(root / "ingest" / "partial" / "data")
    make_file(root / "diffoci.db")
    return root


@pytest.mark.parametrize("used", [False, True], ids=["idle", "fresh"])
def test_diffoci_reaps_idle_and_keeps_fresh(home, root, now, used):
    store(root)
    nights(home, now, *([root / "blobs"] if used else []), env=env_of(root))
    assert root.exists() is used


def test_diffoci_whole_root_unit(home, root, now):
    store(root)
    nights(home, now, root / "blobs" / "sha256" / "abc", env=env_of(root))
    # One fresh blob keeps the store: no part of it is a unit.
    assert all((root / part).exists() for part in ("blobs", "labels", "ingest", "diffoci.db"))
    assert list(state_units(CHORE)) == [str(root)]


def test_diffoci_whole_root_goes_in_one_piece(home, root, now):
    store(root)
    nights(home, now, env=env_of(root))
    assert not root.exists()
    assert list(state_units(CHORE)) == [str(root)]


def test_diffoci_open_file_keeps_the_root(home, root, now, held):
    store(root)
    held(root / "diffoci.db")
    result = nights(home, now, env=env_of(root))
    assert (root / "diffoci.db").exists()
    assert "kept" in result.stderr and "in use" in result.stderr


def test_symlinked_root_is_never_followed(home, root, now, tmp_path):
    target = make_dir(tmp_path / "target")
    root.symlink_to(target)
    result = nights(home, now, env=env_of(root))
    assert root.is_symlink() and (target / "data").exists()
    assert result.stderr.count(f"{root} is a symlink") == 1


def test_missing_root_is_no_error(home, root, now):
    result = chore(CHORE, home, now, env=env_of(root))
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_diffoci_dry_run_changes_nothing(home, root, now):
    store(root)
    dry_run_changes_nothing(CHORE, home, now, [root], env=env_of(root))


# The default root =====


@pytest.mark.macos
def test_default_root_on_macos(home, now):
    old = make_dir(home / "Library" / "Caches" / "diffoci")
    nights(home, now)
    assert not old.exists()


@pytest.mark.linux
def test_default_root_on_linux(home, now):
    old = make_dir(home / ".cache" / "diffoci")
    nights(home, now)
    assert not old.exists()


def test_default_root_of_a_user(home, monkeypatch):
    module = load_chore(CHORE)
    assert module.default_root("darwin", 501) == home / "Library" / "Caches" / "diffoci"
    assert module.default_root("linux", 1000) == home / ".cache" / "diffoci"
    monkeypatch.setenv("XDG_CACHE_HOME", "/xdg")
    assert module.default_root("linux", 1000) == Path("/xdg/diffoci")
    assert module.default_root("darwin", 501) == home / "Library" / "Caches" / "diffoci"


def test_default_root_of_root_is_var_cache(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", "/xdg")
    for platform in ("darwin", "linux"):
        assert module.default_root(platform, 0) == Path("/var/cache/diffoci")


def test_a_relative_xdg_cache_home_gives_var_cache(monkeypatch):
    """diffoci warns and falls back to /var/cache/diffoci when os.UserCacheDir fails."""
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert module.default_root("linux", 1000) == Path("/var/cache/diffoci")
    assert module.default_root("darwin", 501).name == "diffoci"  # macOS ignores XDG_CACHE_HOME


def test_diffoci_local_cache_wins(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("DIFFOCI_LOCAL_CACHE", "/given")
    assert module.default_root("linux", 0) == Path("/given")
    assert module.default_root("darwin", 501) == Path("/given")


@pytest.mark.parametrize("value", ["", "relative"])
def test_diffoci_local_cache_must_be_absolute(home, now, value):
    result = chore(CHORE, home, now, env={"DIFFOCI_LOCAL_CACHE": value})
    assert result.returncode == 1
    assert "DIFFOCI_LOCAL_CACHE" in result.stderr
