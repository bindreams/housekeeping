import errno
import os
import runpy
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from dirfixtures import (
    chore,
    dry_run_changes_nothing,
    load_chore,
    make_dir,
    make_file,
    read_tree,
    state_units,
    two_nights,
)

from housekeeping.platform import move as real_move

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


PARTS = ("blobs", "labels", "ingest", "diffoci.db")


def is_empty_dir(path):
    return path.is_dir() and not any(path.iterdir())


@pytest.mark.parametrize("used", [False, True], ids=["idle", "fresh"])
def test_diffoci_reaps_idle_and_keeps_fresh(home, root, now, used):
    store(root)
    nights(home, now, *([root / "blobs"] if used else []), env=env_of(root))
    assert (not is_empty_dir(root)) is used


def test_diffoci_whole_group_unit(home, root, now):
    store(root)
    nights(home, now, root / "blobs" / "sha256" / "abc", env=env_of(root))
    # One fresh blob keeps every entry: the content store and the database go together.
    assert all((root / part).exists() for part in PARTS)
    assert list(state_units(CHORE)) == [str(root / "diffoci.db")]


def test_diffoci_idle_group_goes_and_the_root_stays(home, root, now):
    store(root)
    nights(home, now, env=env_of(root))
    assert is_empty_dir(root)
    assert list(state_units(CHORE)) == [str(root / "diffoci.db")]


@pytest.mark.parametrize("recreated", ["blobs", "ingest"])
def test_the_database_never_stays_without_its_blobs(home, root, now, monkeypatch, recreated):
    """The last entry cannot move, and diffoci made an earlier one again, so that stays away."""
    store(root)
    assert chore(CHORE, home, now, env=env_of(root)).returncode == 0

    def move(src, dst):
        if src == root / "labels":
            make_file(root / recreated / "new")
            raise PermissionError(errno.EACCES, "denied", str(src))
        real_move(src, dst)

    monkeypatch.setattr("housekeeping.platform.move", move)
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("DIFFOCI_LOCAL_CACHE", str(root))
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(now + 3 * 86400))
    with pytest.raises(SystemExit) as stop:
        load_chore(CHORE).main()
    assert stop.value.code == 1
    assert (root / recreated / "new").exists()
    assert not (root / "blobs" / "sha256" / "abc").exists()
    assert not (root / "diffoci.db").exists()


def test_diffoci_idle_evidence_covers_each_entry(home, root, now):
    store(root)
    for part in PARTS:
        nights(home, now, root / part, env=env_of(root))
        assert all((root / name).exists() for name in PARTS), part


def test_diffoci_empty_root_has_no_unit(home, root, now):
    root.mkdir()
    nights(home, now, env=env_of(root))
    assert is_empty_dir(root)
    assert list(state_units(CHORE)) == []


def test_diffoci_open_file_keeps_the_group(home, root, now, held):
    store(root)
    held(root / "diffoci.db")
    result = nights(home, now, env=env_of(root))
    assert all((root / part).exists() for part in PARTS)
    assert "kept" in result.stderr and "in use" in result.stderr


def test_symlinked_root_is_followed_and_stays_a_link_to_an_empty_directory(
    home, root, now, tmp_path
):
    real = store(tmp_path / "real")
    root.symlink_to(real)
    result = nights(home, now, env=env_of(root))
    assert root.is_symlink() and is_empty_dir(real)
    assert f"{root} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr
    assert list(state_units(CHORE)) == [str(real / "diffoci.db")]


def test_a_fresh_entry_keeps_the_group_of_a_symlinked_root(home, root, now, tmp_path):
    real = store(tmp_path / "real")
    root.symlink_to(real)
    nights(home, now, real / "blobs", env=env_of(root))
    assert all((real / part).exists() for part in PARTS)


FAILING_STAT = textwrap.dedent(
    """\
    import os

    real = os.scandir
    failing = os.environ["DIFFOCI_TEST_FAILING_ENTRY"]


    def plain(path):
        return str(path).removeprefix("\\\\\\\\?\\\\")


    class Entry:
        def __init__(self, entry):
            self.entry = entry
            self.name = entry.name

        def stat(self, *, follow_symlinks=True):
            if plain(self.entry.path) == failing:
                raise PermissionError(13, "Permission denied", failing)
            return self.entry.stat(follow_symlinks=follow_symlinks)

        def __getattr__(self, name):
            return getattr(self.entry, name)


    class Scan:
        def __init__(self, scan):
            self.scan = scan

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self.scan.__exit__(*exc)

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self.scan))



    def scandir(path="."):
        if plain(path) == failing:
            raise PermissionError(13, "Permission denied", failing)
        return Scan(real(path))


    os.scandir = scandir
    """
)


@pytest.mark.parametrize("part", PARTS)
def test_an_entry_that_cannot_be_read_keeps_the_whole_store(home, root, now, tmp_path, part):
    """The lstat of one entry fails, so the group would miss it. The store goes whole or not at all."""
    store(root)
    inject = tmp_path / "inject"
    inject.mkdir()
    (inject / "sitecustomize.py").write_text(FAILING_STAT)
    env = {
        **env_of(root),
        "PYTHONPATH": str(inject),
        "DIFFOCI_TEST_FAILING_ENTRY": str(root / part),
    }
    assert chore(CHORE, home, now, env=env_of(root)).returncode == 0
    result = chore(CHORE, home, now + 3 * 86400, env=env)
    assert result.returncode == 1, result.stderr
    assert str(root / part) in result.stderr.replace("\\\\", "\\")  # an OSError quotes it
    assert result.stderr.count("keeps the whole store") == 1, result.stderr
    assert all((root / name).exists() for name in PARTS)


@pytest.mark.parametrize("part", [None, *PARTS])
def test_an_entry_or_root_that_was_reported_earlier_still_keeps_the_whole_store(
    home, root, now, tmp_path, monkeypatch, capsys, part
):
    """The earlier report must not hide the failed read from the keep-whole decision."""
    store(root)
    failing = root if part is None else root / part
    monkeypatch.setattr(os, "scandir", os.scandir)  # restores it after the test
    monkeypatch.setenv("DIFFOCI_TEST_FAILING_ENTRY", str(failing))
    inject = tmp_path / "inject.py"
    inject.write_text(FAILING_STAT)
    runpy.run_path(str(inject))  # replaces os.scandir
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("DIFFOCI_LOCAL_CACHE", str(root))
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(now + 3 * 86400))
    module = load_chore(CHORE)
    real_children = module.children

    ctxs = []
    real_start = module.Context.start

    def start(chore):
        ctxs.append(real_start(chore))
        return ctxs[0]

    def children(path, **kwargs):
        ctxs[0].fail(f"{failing}: an earlier read failed", path=failing)
        return real_children(path, **kwargs)

    monkeypatch.setattr(module, "Context", SimpleNamespace(start=start))

    monkeypatch.setattr(module, "children", children)
    with pytest.raises(SystemExit) as stop:
        module.main()
    err = capsys.readouterr().err
    assert stop.value.code == 1
    assert err.count("keeps the whole store") == 1, err
    assert "freed 0 bytes in 0 units, 1 errors" in err, err
    assert all((root / name).exists() for name in PARTS)


def test_missing_root_is_no_error(home, root, now):
    result = chore(CHORE, home, now, env=env_of(root))
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_diffoci_dry_run_changes_nothing(home, root, now):
    store(root)
    read_tree(root)
    dry_run_changes_nothing(CHORE, home, now, [root / "diffoci.db"], env=env_of(root))  # the group


# The default root =====


@pytest.mark.macos
def test_default_root_on_macos(home, now):
    old = make_dir(home / "Library" / "Caches" / "diffoci")
    nights(home, now)
    assert is_empty_dir(old)


@pytest.mark.linux
def test_default_root_on_linux(home, now):
    old = make_dir(home / ".cache" / "diffoci")
    nights(home, now)
    assert is_empty_dir(old)


@pytest.mark.windows
def test_default_root_on_windows(home, now):
    old = make_dir(home / "AppData" / "Local" / "diffoci")
    nights(home, now)
    assert is_empty_dir(old)


@pytest.mark.parametrize("value", [None, ""])
def test_default_root_on_windows_needs_local_app_data(monkeypatch, value):
    """diffoci would use /var/cache/diffoci, on the drive of its working directory."""
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    if value is not None:
        monkeypatch.setenv("LOCALAPPDATA", value)
    with pytest.raises(ValueError, match="LocalAppData"):
        load_chore(CHORE).default_root("win32")


def test_default_root_of_a_user(home, monkeypatch):
    module = load_chore(CHORE)
    assert module.default_root("darwin", 501) == home / "Library" / "Caches" / "diffoci"
    assert module.default_root("linux", 1000) == home / ".cache" / "diffoci"
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert module.default_root("linux", 1000) == Path(os.path.abspath("/xdg/diffoci"))
    assert module.default_root("darwin", 501) == home / "Library" / "Caches" / "diffoci"


def test_default_root_of_root_is_var_cache(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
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
    monkeypatch.setenv("DIFFOCI_LOCAL_CACHE", os.path.abspath("/given"))
    assert module.default_root("linux", 0) == Path(os.path.abspath("/given"))
    assert module.default_root("darwin", 501) == Path(os.path.abspath("/given"))


@pytest.mark.parametrize("value", ["", "relative"])
def test_diffoci_local_cache_must_be_absolute(home, now, value):
    result = chore(CHORE, home, now, env={"DIFFOCI_LOCAL_CACHE": value})
    assert result.returncode == 1
    assert "DIFFOCI_LOCAL_CACHE" in result.stderr
