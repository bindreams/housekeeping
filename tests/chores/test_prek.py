import importlib.util
import os
import shutil
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    CHORES,
    WINDOWS,
    answer_lookups,
    fake_tool,
    hold_lock,
    names_that_say_little,
    run_chore,
    simulate_now,
    stamp,
    unlistable,
)
from hookfixtures import (
    hook_started,
    make_hook_repo,
    make_pausing_project,
    make_project,
    make_python_project,
    paused_in_hook,
    put,
    run,
    seed_state,
    snapshot,
    tool_env,
    wait_for_flock_waiter,
    without,
)
from uvfixtures import (
    cached_environment,
    make_environment,
    make_wheel,
    pointers_below,
    share_file,
    write_link,
    write_pointer,
    write_pointer_file,
)

from housekeeping import references
from housekeeping.errors import Errors
from housekeeping.platform import try_lock
from housekeeping.references import list_uv_cache

DAY = 86400


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


# Helpers -----


def chore(home, at, *, root=None, env=None):
    section = {} if root is None else {"root": str(root)}
    child_env = {**simulate_now(at), **(env or {})}
    return run_chore("prek", home, {"chores": {"prek": section}}, child_env)


def nights(home, now, **kw):
    """Two nights, 3 days apart. The second one may delete. Return the second result."""
    first = chore(home, now, **kw)
    assert first.returncode == 0, first.stderr
    return chore(home, now + 3 * DAY, **kw)


def old(path, now):
    stamp(path, now - 30 * DAY)
    return path


def prek(env, cwd, *args):
    return run(["prek", *args], env, cwd)


def python_project(home, tmp_path, link_mode):
    """A project whose hook installs a local wheel into a hook venv. uv gets `link_mode`."""
    env = tool_env(tmp_path, home)
    if link_mode:
        env["UV_LINK_MODE"] = link_mode
    wheel = make_wheel(tmp_path / "wheels", "foo")
    return env, make_python_project(env, tmp_path / "project", wheel)


@pytest.fixture
def project(home, tmp_path):
    """A project with a hook from a local repository, and the environment that runs prek on it."""
    env = tool_env(tmp_path, home)
    hooks = tmp_path / "hooks-src"
    rev = make_hook_repo(env, hooks)
    return env, make_project(env, tmp_path / "project", hooks, rev)


# Real prek -----


@pytest.mark.prek
def test_prek_cache_reaped_and_prek_recovers(home, tmp_path, project, now):
    env, work = project
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    cloned = [p for p in (root / "repos").iterdir()]
    assert cloned
    put(root, "hooks", "env", "bin")
    put(root, "scratch", "tmp")
    put(root, "tools", "uv", "uv")
    put(root, "cache", "go", "mod", "file")
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    for name in ("repos", "hooks", "scratch", "tools"):
        assert list((root / name).iterdir()) == [], name
    assert list((root / "cache" / "go").iterdir()) == []
    assert (root / "README").exists() and (root / "prek.log").exists()
    again = prek(env, work, "run", "--all-files")
    assert "Passed" in again.stdout, again.stdout
    assert [p.name for p in (root / "repos").iterdir()] == [p.name for p in cloned]


@pytest.mark.prek
def test_the_chore_finds_the_cache_that_prek_makes_without_prek_home(home, project, now):
    env, work = project
    del env["PREK_HOME"]
    prek(env, work, "run", "--all-files")
    root = home / "AppData" / "Local" / "prek" if WINDOWS else Path(env["XDG_CACHE_HOME"], "prek")
    [cloned] = (root / "repos").iterdir()
    result = nights(home, now, env={"XDG_CACHE_HOME": env["XDG_CACHE_HOME"]})
    assert result.returncode == 0, result.stderr
    assert not cloned.exists()


@pytest.mark.prek
def test_prek_update_recovers_after_its_git_history_went(home, tmp_path, project, now):
    env, work = project
    root = Path(env["PREK_HOME"])
    prek(env, work, "update")
    [history] = (root / "updates").iterdir()
    assert (history / "git" / "HEAD").exists()
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not history.exists()
    prek(env, work, "update")
    assert (history / "git" / "HEAD").exists()


def hook_venv(root):
    (venv,) = (root / "hooks").glob("python-*")
    return venv


def links_into_archives(root):
    """The symlinks below `hooks` that point into `cache/uv/archive-v*`."""
    found = []
    for top, dirs, files in os.walk(root / "hooks", followlinks=False):
        for name in (*dirs, *files):
            path = Path(top, name)
            if path.is_symlink() and "/cache/uv/archive-v" in Path(os.readlink(path)).as_posix():
                found.append(path)
    return found


@pytest.mark.prek
def test_prek_symlink_mode_hook_venv_keeps_its_archive(home, tmp_path, now):
    """With UV_LINK_MODE=symlink the hook venv links into its archive, so the archive stays."""
    env, work = python_project(home, tmp_path, "symlink")
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    venv = hook_venv(root)
    cache = (root / "cache" / "uv").resolve()  # os.readlink on Windows gives a `\\?\` path
    archives = {link.resolve().relative_to(cache).parts[:2] for link in links_into_archives(root)}
    assert archives, "uv made no symlink into an archive"
    archives = [root / "cache" / "uv" / Path(*parts) for parts in archives]
    assert chore(home, now, root=root).returncode == 0
    stamp(venv / "pyvenv.cfg", now + 19 * DAY)  # a hook run
    result = chore(home, now + 20 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert venv.exists() and all(a.exists() for a in archives), result.stderr
    assert "Passed" in prek(env, work, "run", "--all-files").stdout
    late = chore(home, now + 40 * DAY, root=root)  # no use: the venv goes, then its archive
    assert late.returncode == 0, late.stderr
    assert not venv.exists() and not any(a.exists() for a in archives)
    assert "Passed" in prek(env, work, "run", "--all-files").stdout


@pytest.mark.prek
def test_prek_default_link_mode_archive_goes_after_14_days(home, tmp_path, now):
    """Without symlinks, no venv points into an archive. The archive goes by its age."""
    env, work = python_project(home, tmp_path, None)
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    archives = list(root.glob("cache/uv/archive-v*/*"))
    assert archives and not links_into_archives(root)
    assert chore(home, now, root=root).returncode == 0
    stamp(hook_venv(root) / "pyvenv.cfg", now + 9 * DAY)
    young = chore(home, now + 10 * DAY, root=root)
    assert young.returncode == 0, young.stderr
    assert all(a.exists() for a in archives)
    stamp(hook_venv(root) / "pyvenv.cfg", now + 19 * DAY)  # the venv stays, the archive goes
    result = chore(home, now + 20 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert hook_venv(root).exists() and not any(a.exists() for a in archives)
    assert "Passed" in prek(env, work, "run", "--all-files").stdout


def pointer_files(root):
    """The pointers below `cache/uv/wheels-v*` and `cache/uv/sdists-v*`."""
    uv = uv_dir(root)
    return [
        pointer
        for pattern in ("wheels-v*", "sdists-v*")
        for bucket in uv.glob(pattern)
        for pointer in pointers_below(bucket, uv)
    ]


@pytest.mark.prek
@pytest.mark.parametrize("link_mode", [None, "symlink"], ids=["default", "symlink"])
def test_uv_fails_on_every_command_when_the_archive_behind_a_pointer_is_gone(
    home, tmp_path, link_mode
):
    """uv does not rebuild the archive of a wheel from a local path, which this hook installs.

    This is why the chore counts the pointers as references.
    """
    env, work = python_project(home, tmp_path, link_mode)
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    (pointer,) = pointer_files(root)
    [held] = pointers_below(pointer.parent, uv_dir(root)).values()
    shutil.rmtree(held)
    missing = "os error 3" if WINDOWS else "No such file or directory"
    for _ in range(3):
        shutil.rmtree(root / "hooks")
        result = run(["prek", "run", "--all-files"], env, work, check=False)
        assert result.returncode != 0 and missing in result.stderr, result
        assert os.path.lexists(pointer) and not held.exists()


@pytest.mark.prek
def test_prek_pointer_keeps_its_archive_and_prek_recovers(home, tmp_path, now):
    """The pointer is in use, so the archive stays past 14 days. A new hook venv needs it."""
    env, work = python_project(home, tmp_path, None)
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    (pointer,) = pointer_files(root)
    archives = list(root.glob("cache/uv/archive-v*/*"))
    assert chore(home, now, root=root).returncode == 0
    use(hook_venv(root), now + 19 * DAY)
    for path in pointer.parent.parent.rglob("*"):
        stamp(path, now + 19 * DAY)  # uv reads the pointer on every install
    result = chore(home, now + 20 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert os.path.lexists(pointer) and all(a.exists() for a in archives)
    shutil.rmtree(root / "hooks")
    assert "Passed" in prek(env, work, "run", "--all-files").stdout


def pausing_project(home, tmp_path):
    """A `make_pausing_project` and the environment that runs prek on it."""
    env = tool_env(tmp_path, home)
    return env, make_pausing_project(env, tmp_path / "project")


@pytest.mark.prek
@pytest.mark.linux
def test_prek_waits_while_the_chore_holds_the_cache_lock(home, tmp_path):
    """prek waits on the chore's exclusive flock of `<cache>/.lock` and starts no hook until
    the chore lets go. `/proc/locks` shows prek blocked on that flock."""
    env, work = pausing_project(home, tmp_path)
    lock = Path(env["PREK_HOME"]) / ".lock"
    lock.parent.mkdir(parents=True, exist_ok=True)  # try_lock takes no lock in a missing dir
    with ExitStack() as held:  # on a failure, the lock is let go after prek is killed
        assert held.enter_context(try_lock(lock)), "the chore's lock was busy"

        def release_once_prek_waits(child, ready):
            wait_for_flock_waiter(child, lock, ready)
            assert not hook_started(ready), "the hook started while the chore held the lock"
            held.close()

        argv = ["prek", "run", "--all-files"]
        with paused_in_hook(argv, env, work, before_hook=release_once_prek_waits):
            pass


@pytest.mark.prek
def test_running_prek_keeps_the_chore_out(home, tmp_path, now):
    """prek holds a shared flock on `<cache>/.lock` while it runs, and the chore's exclusive
    flock of the same file finds it busy."""
    env, work = pausing_project(home, tmp_path)
    root = Path(env["PREK_HOME"])
    patch = put(root, "patches", "p")
    stamp(patch, now - 100 * DAY)
    with paused_in_hook(["prek", "run", "--all-files"], env, work):
        result = chore(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert "prek holds the cache lock" in result.stderr and patch.exists()
    assert chore(home, now, root=root).returncode == 0
    assert not patch.exists()


@pytest.mark.prek
def test_prek_dry_run_changes_nothing(home, tmp_path, now):
    """No file below the cache, the fake home or the tool directories changes in a dry run.

    The snapshot comes before any chore run. The state file that makes the units idle is
    written by hand, so the dry run is the only chore run. The hook installs a wheel, so the
    uv sub-cache has archives.
    """
    env, work = python_project(home, tmp_path, None)
    root = Path(env["PREK_HOME"])
    prek(env, work, "run", "--all-files")
    put(root, "cache", "go", "mod", "file")
    stamp(put(root, "patches", "p"), now - 100 * DAY)
    assert list(root.glob("cache/uv/archive-v*/*")) and list(root.glob("hooks/python-*"))
    units = [*root.glob("*/*"), *root.glob("cache/*/*"), *root.glob("cache/uv/*/*")]
    seed_state(home, "prek", units, now - 30 * DAY)
    watched = (home, root, tmp_path / "xdg-cache", tmp_path / "xdg-data", tmp_path / "xdg-config")
    ran = tuple(hook_venv(root).glob("Scripts/python.exe"))  # by the hook, on Windows
    before = without(home, snapshot(*watched, ran=ran), ".config", ".local")
    result = chore(home, now + 20 * DAY, root=root, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    for part in ("hooks/python-", "cache/uv/archive-v0/", "cache/go/mod", "patches/p"):
        assert f"would delete {root}{os.sep}{part.replace('/', os.sep)}" in result.stderr, (
            result.stderr
        )
    assert without(home, snapshot(*watched, ran=ran), ".config", ".local") == before


# Fake trees: no prek needed -----


def test_units_are_the_children_and_the_cache_entries(home, tmp_path, now):
    root = tmp_path / "prek"
    gone = [
        put(root, "repos", "a", "file"),
        put(root, "hooks", "b", "file"),
        put(root, "scratch", "c"),
        put(root, "tools", "d", "file"),
        put(root, "updates", "0a", "file"),
        put(root, "cache", "go", "e", "file"),
        put(root, "cache", "npm", "f"),
    ]
    kept = [
        put(root, "README"),
        put(root, "config-tracking.json"),
        put(root, "cache", "shallow"),
        put(root, "other", "x", "file"),
    ]
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not any(os.path.lexists(path.parent if path.name == "file" else path) for path in gone)
    assert all(p.exists() for p in kept)
    for name in ("repos", "hooks", "scratch", "tools", "updates", "cache"):
        assert (root / name).is_dir(), name


def test_prek_logs_untouched(home, tmp_path, now):
    root = tmp_path / "prek"
    logs = [
        old(put(root, "prek.log"), now),
        old(put(root, "cache", "npm", "_logs", "a.log"), now),
        old(put(root, "cache", "_logs", "b.log"), now),
    ]
    put(root, "cache", "npm", "_cacache")
    before = [(p.read_text(), os.lstat(p).st_mtime_ns) for p in logs]
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not (root / "cache" / "npm" / "_cacache").exists()
    assert [(p.read_text(), os.lstat(p).st_mtime_ns) for p in logs] == before


def test_patches_kept_for_ninety_days(home, tmp_path, now):
    root = tmp_path / "prek"
    young = put(root, "patches", "young")
    older = put(root, "patches", "older")
    stamp(young, now - 89 * DAY)
    stamp(older, now - 91 * DAY)
    result = chore(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert young.exists() and not older.exists()


def test_busy_lock_finishes_without_deletions(home, tmp_path, now):
    root = tmp_path / "prek"
    units = [put(root, "repos", "a"), put(root, "cache", "go", "b"), put(root, "patches", "p")]
    stamp(units[2], now - 100 * DAY)
    with hold_lock(root / ".lock"):
        result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert all(p.exists() for p in units)
    assert "prek holds the cache lock" in result.stderr
    assert "deleted" not in result.stderr.replace("freed", "")
    freed = nights(home, now + 10 * DAY, root=root)
    assert freed.returncode == 0, freed.stderr
    assert not any(p.exists() for p in units)


DEFAULT = "AppData/Local/prek" if WINDOWS else ".cache/prek"


@pytest.mark.parametrize("where", ["config-root", "prek-home", "tilde", "xdg", "default"])
def test_cache_root_resolution(home, tmp_path, now, where):
    chosen = {
        "config-root": tmp_path / "chosen",
        "prek-home": tmp_path / "chosen",
        "tilde": home / "chosen",
        "xdg": home / DEFAULT if WINDOWS else tmp_path / "xdg" / "prek",
        "default": home / DEFAULT,
    }[where]
    env = {
        "config-root": {"PREK_HOME": str(tmp_path / "decoy-home")},
        "prek-home": {"PREK_HOME": str(chosen), "XDG_CACHE_HOME": str(tmp_path / "decoy-xdg")},
        "tilde": {"PREK_HOME": "~/chosen"},
        "xdg": {"XDG_CACHE_HOME": str(tmp_path / "xdg")},
        "default": {},
    }[where]
    decoys = [
        put(tmp_path / "decoy-home", "repos", "x"),
        put(home / DEFAULT, "repos", "x"),
        put(tmp_path / "xdg" / "prek", "repos", "x"),
    ]
    decoys = [path for path in decoys if chosen not in path.parents]
    stale = put(chosen, "repos", "x")
    root = chosen if where == "config-root" else None
    result = nights(home, now, root=root, env=env)
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert all(p.exists() for p in decoys)


@pytest.mark.parametrize("variable", ["PREK_HOME", "root"])
def test_relative_root_is_an_error(home, tmp_path, now, variable):
    unit = put(tmp_path / "relative", "repos", "x")
    if variable == "root":
        result = chore(home, now, root="relative")
    else:
        result = chore(home, now, env={"PREK_HOME": "relative"})
    assert result.returncode == 1
    assert unit.exists()


@pytest.mark.parametrize("value", [".", "~x"])
def test_a_prek_home_that_is_not_absolute_is_one_error(home, now, value):
    result = chore(home, now, env={"PREK_HOME": value})
    assert result.returncode == 1 and "Traceback" not in result.stderr
    assert f"PREK_HOME must be an absolute path, not {value!r}" in result.stderr


@pytest.mark.parametrize("value", ["", "relative"])
def test_empty_and_relative_xdg_cache_home_are_ignored(home, tmp_path, now, value):
    stale = put(home / DEFAULT, "repos", "x")
    decoy = put(tmp_path / "relative" / "prek", "repos", "x")
    result = nights(home, now, env={"XDG_CACHE_HOME": value})
    assert result.returncode == 0, result.stderr
    assert not stale.exists() and decoy.exists()


def test_the_default_root_on_windows(tmp_path, monkeypatch, prekchore):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert prekchore.default_root(prek_context(), "win32") == tmp_path / "local" / "prek"


def test_a_relative_localappdata_is_an_error(monkeypatch, prekchore):
    """prek takes it from its working directory, which the chore cannot know."""
    monkeypatch.setenv("LOCALAPPDATA", "relative")
    ctx = prek_context()
    assert prekchore.default_root(ctx, "win32") is None
    assert len(ctx.errors) == 1 and "LOCALAPPDATA" in ctx.errors[0]


@pytest.mark.windows
@pytest.mark.parametrize("value", [None, ""])
def test_without_localappdata_the_default_root_is_in_the_known_folder(
    tmp_path, monkeypatch, prekchore, value
):
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path / "known"))
    if value is None:
        monkeypatch.delenv("LOCALAPPDATA")
    else:
        monkeypatch.setenv("LOCALAPPDATA", value)
    assert prekchore.default_root(prek_context()) == tmp_path / "known" / "prek"


def test_missing_root_is_no_error(home, tmp_path, now):
    assert nights(home, now, root=tmp_path / "nope").returncode == 0
    assert not (tmp_path / "nope").exists()


@pytest.mark.parametrize(
    "name", ["repos", "hooks", "scratch", "tools", "updates", "cache", "patches"]
)
def test_symlinked_directory_skipped_and_warned(home, tmp_path, now, name):
    root = tmp_path / "prek"
    root.mkdir()
    target = tmp_path / "elsewhere"
    inner = {"cache": ("go", "x", "f"), "patches": ("p",)}.get(name, ("x", "f"))
    stale = put(target, *inner)
    stamp(stale, now - 100 * DAY)
    (root / name).symlink_to(target)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert stale.exists()
    assert f"{root / name} is a symlink" in result.stderr


def test_symlinked_uv_cache_skipped_and_warned(home, tmp_path, now):
    root = tmp_path / "prek"
    target = tmp_path / "elsewhere"
    kept = [put(target, "archive-v0", "a1", "data").parent, put(target, "wheels-v7", "url", "h")]
    for path in kept:
        stamp(path, now - 100 * DAY)
    (root / "cache").mkdir(parents=True)
    (root / "cache" / "uv").symlink_to(target)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert all(p.exists() for p in kept)
    assert result.stderr.count(f"{root / 'cache' / 'uv'} is a symlink") == 1, result.stderr


def test_symlinked_archive_bucket_skipped_and_warned_once(home, tmp_path, now):
    root = tmp_path / "prek"
    target = tmp_path / "elsewhere"
    kept = put(target, "a1", "data").parent
    stamp(kept, now - 100 * DAY)
    (root / "cache" / "uv").mkdir(parents=True)
    (uv_dir(root) / "archive-v0").symlink_to(target)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert kept.exists()
    assert result.stderr.count(f"{uv_dir(root) / 'archive-v0'} is a symlink") == 1, result.stderr


@pytest.mark.parametrize("scan", ["uv", "archive-v0", "wheels-v7"])
def test_a_failing_uv_scan_is_one_error(home, tmp_path, now, scan):
    """The listing and the reference walk read the same directory. It is one error."""
    root = tmp_path / "prek"
    archive(root, "a1", now)
    directory = uv_dir(root) if scan == "uv" else uv_dir(root) / scan
    directory.mkdir(exist_ok=True)
    with unlistable(directory, 0o300):
        result = chore(home, now, root=root)
    assert result.returncode == 1
    assert "freed 0 bytes in 0 units, 1 errors" in result.stderr, result.stderr


def test_symlinked_root_is_followed_and_a_symlink_below_it_is_skipped(home, tmp_path, now):
    real = tmp_path / "real"
    stale = put(real, "repos", "x")
    kept = put(tmp_path / "elsewhere", "x", "f")
    (real / "hooks").symlink_to(tmp_path / "elsewhere")
    root = tmp_path / "prek"
    root.symlink_to(real)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not stale.exists() and kept.exists()
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count(f"{real / 'hooks'} is a symlink") == 1


def test_symlinked_root_keeps_the_archives_that_links_name(home, tmp_path, now):
    """A hook venv links to archives by the real path or by the path through the symlink."""
    real = tmp_path / "real"
    root = tmp_path / "prek"
    root.symlink_to(real)
    by_real = archive(real, "a1", now)
    by_link = archive(real, "a2", now)
    pointed = archive(real, "a4", now)
    orphan = archive(real, "a3", now)
    venv = venv_in(real)
    link(venv, "lib/real", by_real / "data")
    link(venv, "lib/alias", uv_dir(root) / "archive-v0" / "a2" / "data")
    unit = pointer(real, "url", pointed)
    for path in (venv, unit, *unit.rglob("*")):
        stamp(path, now + 2 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert by_real.exists() and by_link.exists() and pointed.exists()
    assert not orphan.exists()
    assert REFERENCES not in result.stderr


def test_symlink_unit_is_removed_not_followed(home, tmp_path, now):
    root = tmp_path / "prek"
    target = put(tmp_path / "elsewhere", "keep")
    (root / "repos").mkdir(parents=True)
    (root / "repos" / "link").symlink_to(target.parent)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not os.path.lexists(root / "repos" / "link")
    assert target.exists()


def test_the_chore_never_runs_prek(home, tmp_path, now):
    """A `prek` on PATH that records a call would show it."""
    fake = fake_tool(tmp_path / "bin" / "prek", {})
    root = tmp_path / "prek"
    put(root, "repos", "x")
    path = f"{fake.path.parent}{os.pathsep}{os.environ['PATH']}"
    first = chore(home, now, root=root, env={"PATH": path})
    assert first.returncode == 0, first.stderr
    result = chore(home, now + 3 * DAY, env={"PATH": path, "PREK_HOME": str(root)})
    assert result.returncode == 0, result.stderr
    assert fake.calls == []
    assert not (root / "repos" / "x").exists()


# The uv sub-cache -----

REFERENCES = "archive references are unknown"


@pytest.fixture
def prekchore():
    spec = importlib.util.spec_from_file_location("prek_chore", CHORES / "prek.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def uv_dir(root):
    return root / "cache" / "uv"


def archive(root, name, now, *, age=30, version=0):
    """An archive directory whose mtime is `age` days before `now`."""
    path = put(uv_dir(root) / f"archive-v{version}", name, "data").parent
    stamp(path, now - age * DAY)
    return path


def venv_in(root, name="python-x"):
    return put(root, "hooks", name, "pyvenv.cfg").parent


def link(venv, rel, target):
    """A symlink `venv/rel` that points to `target`. The link is relative when `target` is."""
    path = venv / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


def relative(venv, rel, target):
    return link(venv, rel, os.path.relpath(target, (venv / rel).parent))


def use(venv, at):
    stamp(venv / "pyvenv.cfg", at)


def test_prek_uv_subcache_lock_and_archive_rule(home, tmp_path, now):
    root = tmp_path / "prek"
    absolute = archive(root, "a1", now)
    rel = archive(root, "a2", now)
    orphan = archive(root, "a3", now)
    young = archive(root, "a4", now, age=9)
    wheels = put(root, "cache", "uv", "wheels-v7", "url", "h.msgpack")
    stale = put(root, "hooks", "stale", "f")
    venv = venv_in(root)
    link(venv, "lib/abs", absolute / "data")
    relative(venv, "lib/deeper/rel", rel / "data")
    with hold_lock(uv_dir(root) / ".lock"):  # uv holds its lock: nothing in cache/uv goes
        busy = chore(home, now, root=root)
    assert busy.returncode == 0, busy.stderr
    assert all(p.exists() for p in (absolute, rel, orphan, young, wheels, stale)), busy.stderr
    assert "kept cache/uv: uv holds its cache lock" in busy.stderr
    first = chore(home, now + DAY, root=root)  # the lock is free: an unreferenced old archive goes
    assert first.returncode == 0, first.stderr
    assert not orphan.exists()
    assert all(p.exists() for p in (absolute, rel, young, wheels, stale, uv_dir(root) / ".lock"))
    use(venv, now + 3 * DAY)
    second = chore(home, now + 4 * DAY, root=root)  # the idle units go
    assert second.returncode == 0, second.stderr
    assert not wheels.exists() and not stale.exists()
    assert all(p.exists() for p in (absolute, rel, young))


@pytest.mark.parametrize("doubt", [False, True])
def test_prek_file_objects_go_with_their_archives(home, tmp_path, now, doubt):
    """An object is no unit of its own: idle for long, it stays while an archive has it."""
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    of_held, of_orphan = share_file(held), share_file(orphan)
    unused = share_file(archive(root, "gone", now))
    shutil.rmtree(uv_dir(root) / "archive-v0" / "gone")
    for path in (held, orphan, of_held, of_orphan):
        stamp(path, now - 30 * DAY)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    use(venv, now + 2 * DAY)
    if doubt:
        (uv_dir(root) / "wheels-v7").symlink_to(tmp_path / "missing")
    result = nights(home, now, root=root)
    assert result.returncode == 0 and (REFERENCES in result.stderr) is doubt, result.stderr
    assert held.exists() and of_held.exists() and not unused.exists()
    assert orphan.exists() is of_orphan.exists() is doubt


def test_prek_archive_goes_when_its_venv_goes(home, tmp_path, now):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not venv.exists() and not held.exists()


def pointer(root, kind, held, write=write_pointer):
    """`wheels-v7/<kind>/h/foo/p`, a pointer to the archive `held`.

    Return `wheels-v7/<kind>`, the unit that goes by idle time.
    """
    unit = put(uv_dir(root), "wheels-v7", kind, "h", "foo", "p.rev").parent.parent.parent
    write(unit / "h" / "foo" / "p", held)
    return unit


@pytest.mark.parametrize("write", [write_link, write_pointer_file])
def test_prek_pointer_keeps_its_archive_until_the_pointer_goes(home, tmp_path, now, write):
    """A pointer that uv used lately needs its archive. An idle pointer goes first, then its archive."""
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    idle = archive(root, "a2", now)
    orphan = archive(root, "a3", now)
    used = pointer(root, "url", held, write)
    gone = pointer(root, "index", idle, write)
    assert chore(home, now, root=root).returncode == 0
    for path in (used, *used.rglob("*")):
        stamp(path, now + 2 * DAY)
    result = chore(home, now + 3 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert used.exists() and held.exists()
    assert not gone.exists() and not idle.exists() and not orphan.exists()
    assert REFERENCES not in result.stderr


def test_prek_stray_file_directly_in_a_pointer_bucket_counts_only_as_a_pointer(home, tmp_path, now):
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    stray = put(uv_dir(root), "wheels-v7", "x")
    write_pointer_file(stray.with_name("p"), held)
    result = chore(home, now, root=root)
    assert result.returncode == 0 and "WARNING" not in result.stderr, result.stderr
    assert held.exists() and not orphan.exists() and stray.exists()


def test_prek_stray_file_with_the_name_of_a_pointer_bucket_changes_nothing(home, tmp_path, now):
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    write_pointer_file(put(uv_dir(root), "wheels-v7", "g", ".lock").with_name("p"), held)
    stray = put(uv_dir(root), "sdists-v10")
    result = chore(home, now, root=root)
    assert result.returncode == 0 and "WARNING" not in result.stderr, result.stderr
    assert held.exists() and not orphan.exists() and stray.exists()


def test_prek_symlink_in_an_unpacked_source_distribution_stops_no_cleaning(home, tmp_path, now):
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    revision = put(uv_dir(root), "sdists-v10", "pypi", "foo", "1.0", "rev", "a.msgpack").parent
    write_pointer(revision / "foo-1.0-py3-none-any", held)
    link(revision, "src/docs/readme", "../README.md")
    result = chore(home, now, root=root)
    assert result.returncode == 0 and "WARNING" not in result.stderr, result.stderr
    assert held.exists() and not orphan.exists()


def test_prek_dry_run_reports_the_archive_of_a_unit_that_would_go(home, tmp_path, now):
    """The unit that would go holds no reference, so its archive would go too."""
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    pointed = archive(root, "a2", now)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    unit = pointer(root, "url", pointed)
    seed_state(home, "prek", [venv, unit], now - 30 * DAY)
    result = chore(home, now + 20 * DAY, root=root, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    for path in (venv, unit, held, pointed):
        assert f"would delete {path}" in result.stderr, result.stderr
        assert path.exists()


@pytest.mark.parametrize("text", ["archive-v0/a3", "x", ""])
def test_prek_reads_no_file_in_hooks(home, tmp_path, now, text):
    """uv writes a pointer only into its cache. A small file of a hook names nothing."""
    root = tmp_path / "prek"
    orphan = archive(root, "a3", now)
    venv = venv_in(root)
    (venv / "small").write_text(text)
    (venv.parent / "loose").write_text(text)
    result = chore(home, now, root=root)
    assert result.returncode == 0 and REFERENCES not in result.stderr, result.stderr
    assert venv.exists() and not orphan.exists()


def test_prek_environments_bucket_pointers_count_as_references(home, tmp_path, now):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    orphan = archive(root, "a3", now)
    group = put(uv_dir(root), "environments-v2", "g", ".f").parent
    write_pointer(group / "env", held)
    assert chore(home, now, root=root).returncode == 0
    for path in (group, *group.rglob("*")):
        stamp(path, now + 2 * DAY)
    result = chore(home, now + 3 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert held.exists() and not orphan.exists()


both = pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])


@both
def test_prek_environment_in_its_uv_cache_keeps_only_the_archives_that_it_links_to(
    home, tmp_path, now, finished
):
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    environment = make_environment(uv_dir(root), tmp_path, finished=finished)
    link(environment, "lib/site-packages/foo.py", held / "data")
    result = chore(home, now, root=root)
    assert result.returncode == 0 and REFERENCES not in result.stderr, result.stderr
    assert environment.exists() and held.exists() and not orphan.exists()
    result = nights(home, now, root=root)
    assert result.returncode == 0 and REFERENCES not in result.stderr, result.stderr
    assert not environment.exists() and not held.exists()


def test_prek_dry_run_counts_no_link_of_an_environment_that_would_go(home, tmp_path, now):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    environment = make_environment(uv_dir(root), tmp_path)
    link(environment, "lib/site-packages/foo.py", held / "data")
    seed_state(home, "prek", [environment], now - 30 * DAY)
    result = chore(home, now + 20 * DAY, root=root, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    for path in (environment, held):
        assert f"would delete {path}" in result.stderr, result.stderr


@both
def test_prek_environment_in_an_archive_keeps_the_archives_that_it_links_to(
    home, tmp_path, now, finished
):
    """The environment itself stays for its pointer, and not for its links to itself."""
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    pointer, environment = cached_environment(uv_dir(root), tmp_path, finished=finished)
    link(environment, "lib/site-packages/foo.py", held / "data")
    stamp(environment, now - 30 * DAY)
    result = chore(home, now, root=root)
    assert result.returncode == 0 and REFERENCES not in result.stderr, result.stderr
    assert environment.exists() and held.exists() and not orphan.exists()
    for night, stays in ((now + 3 * DAY, True), (now + 4 * DAY, False)):
        result = chore(home, night, root=root)
        assert result.returncode == 0 and REFERENCES not in result.stderr, result.stderr
        assert not os.path.lexists(pointer) and not environment.exists()
        assert held.exists() == stays  # the links were read before the environment went


def test_prek_link_to_an_environment_is_a_pointer_and_no_environment(home, tmp_path, now):
    root = tmp_path / "prek"
    environment = archive(root, "env", now)
    (environment / "CACHEDIR.TAG").touch()  # unfinished: it holds no link that names itself
    stamp(environment, now - 30 * DAY)
    orphan = archive(root, "a3", now)
    bucket = uv_dir(root) / "environments-v2"
    bucket.mkdir()
    write_link(bucket / "env", environment)
    result = chore(home, now, root=root)
    assert result.returncode == 0 and "WARNING" not in result.stderr, result.stderr
    assert environment.exists() and not orphan.exists()


def test_prek_venv_links_that_are_no_references_cause_no_doubt(home, tmp_path, now):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    orphan = archive(root, "a3", now)
    outside = put(tmp_path, "interpreter")
    venv = venv_in(root)
    (venv / "lib" / "site").mkdir(parents=True)
    link(venv, "bin/python", outside)  # a file outside the cache
    link(venv, "lib64", "lib")  # a directory that the walk reads through `lib`
    link(venv, "bin/dangling", tmp_path / "missing")
    link(venv, "lib/ghost", uv_dir(root) / "archive-v0" / "nope" / "data")  # no such archive
    (held / "foo").mkdir()
    link(venv, "lib/site/foo", held / "foo")  # a directory inside an archive
    use(venv, now + 2 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert held.exists() and not orphan.exists()
    assert REFERENCES not in result.stderr


@pytest.mark.windows
@pytest.mark.parametrize("name", ["missing letter", "share", "missing share"])
def test_prek_link_by_a_name_that_says_little_keeps_every_archive(home, tmp_path, now, name):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    venv = venv_in(root)
    path = link(venv, "lib/abs", names_that_say_little(held / "data")[name])
    use(venv, now + 2 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert held.exists()
    [warning] = [line for line in result.stderr.splitlines() if REFERENCES in line]
    assert warning.startswith("WARNING:") and str(path) in warning


def doubt_unreadable_directory(root, venv, tmp_path, now):
    hidden = venv / "lib" / "hidden"
    hidden.mkdir(parents=True)
    return hidden


def doubt_file_in_an_archive_through_another_link(root, venv, tmp_path, now):
    alias = link(tmp_path, "alias", uv_dir(root) / "archive-v0" / "a3" / "data")
    link(venv, "lib/through", alias)


def doubt_link_to_the_archive_bucket(root, venv, tmp_path, now):
    link(venv, "lib/all", uv_dir(root) / "archive-v0")


def doubt_symlinked_hooks(root, venv, tmp_path, now):
    moved = tmp_path / "moved-hooks"
    (root / "hooks").rename(moved)
    (root / "hooks").symlink_to(moved)


def doubt_pointer_to_elsewhere(root, venv, tmp_path, now):
    unit = put(uv_dir(root), "wheels-v7", "url", "h", "f").parent
    link(unit, "p", put(tmp_path, "elsewhere", "f"))
    for path in (unit, *unit.rglob("*")):
        stamp(path, now + 2 * DAY)


def doubt_half_written_pointer_file(root, venv, tmp_path, now):
    unit = put(uv_dir(root), "wheels-v7", "url", "h", "p").parent.parent
    (unit / "h" / "p").write_text("archive-v0/")
    for path in (unit, *unit.rglob("*")):
        stamp(path, now + 2 * DAY)


def doubt_pointer_file_beside_a_stray_venv_mark(root, venv, tmp_path, now):
    """The mark hides no pointer, so the archive of `p` cannot go. It is no pointer itself."""
    unit = put(uv_dir(root), "wheels-v7", "url", "pyvenv.cfg").parent
    write_pointer_file(unit / "p", uv_dir(root) / "archive-v0" / "a3")
    for path in (unit, *unit.rglob("*")):
        stamp(path, now + 2 * DAY)


def doubt_pointer_bucket_that_is_a_symlink(root, venv, tmp_path, now):
    link(uv_dir(root), "wheels-v7", put(tmp_path, "elsewhere", "f").parent)


def doubt_unreadable_pointer_directory(root, venv, tmp_path, now):
    hidden = put(uv_dir(root), "wheels-v7", "url", "h", "f").parent
    stamp(hidden.parent, now + 2 * DAY)
    return hidden


def doubt_unreadable_environments_entry(root, venv, tmp_path, now):
    hidden = put(uv_dir(root), "environments-v2", "g", "h", "f").parent
    stamp(hidden.parent, now + 2 * DAY)
    return hidden


DOUBTS = [
    doubt_pointer_to_elsewhere,
    doubt_half_written_pointer_file,
    doubt_pointer_file_beside_a_stray_venv_mark,
    doubt_pointer_bucket_that_is_a_symlink,
    doubt_file_in_an_archive_through_another_link,
    doubt_link_to_the_archive_bucket,
    doubt_symlinked_hooks,
]


@pytest.mark.parametrize("doubt", DOUBTS, ids=lambda f: f.__name__.removeprefix("doubt_"))
def test_prek_doubt_keeps_every_archive_and_warns_once(home, tmp_path, now, doubt):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    orphan = archive(root, "a3", now)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    use(venv, now + 2 * DAY)
    doubt(root, venv, tmp_path, now)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert held.exists() and orphan.exists()
    assert result.stderr.count(REFERENCES) == 1, result.stderr


def outside_directory_outside_hooks(root, venv, tmp_path, now):
    link(venv, "lib/ext", put(tmp_path, "elsewhere", "f").parent)


def outside_venv_that_is_a_symlink(root, venv, tmp_path, now):
    stamp(link(venv.parent, "python-y", put(tmp_path, "elsewhere", "f").parent), now + 2 * DAY)


def outside_environment_with_a_link_to_a_directory_outside(root, venv, tmp_path, now):
    environment = make_environment(uv_dir(root), tmp_path)
    link(environment, "lib/ext", put(tmp_path, "elsewhere", "f").parent)
    stamp(environment / "pyvenv.cfg", now + 2 * DAY)


def outside_archived_environment_with_a_link_to_a_directory_outside(root, venv, tmp_path, now):
    environment = make_environment(uv_dir(root), tmp_path, "env", bucket="archive-v0")
    link(environment, "lib/ext", put(tmp_path, "elsewhere", "f").parent)


OUTSIDE = [
    outside_directory_outside_hooks,
    outside_venv_that_is_a_symlink,
    outside_environment_with_a_link_to_a_directory_outside,
    outside_archived_environment_with_a_link_to_a_directory_outside,
]


@pytest.mark.parametrize("outside", OUTSIDE, ids=lambda f: f.__name__.removeprefix("outside_"))
def test_prek_link_to_a_directory_outside_its_uv_cache_is_no_doubt(home, tmp_path, now, outside):
    root = tmp_path / "prek"
    held, orphan = archive(root, "a1", now), archive(root, "a3", now)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    outside(root, venv, tmp_path, now)
    result = chore(home, now, root=root)
    assert result.returncode == 0 and "WARNING" not in result.stderr, result.stderr
    assert held.exists() and not orphan.exists()


READ_ERRORS = [
    doubt_unreadable_environments_entry,
    doubt_unreadable_pointer_directory,
    doubt_unreadable_directory,
]


@pytest.mark.parametrize("doubt", READ_ERRORS, ids=lambda f: f.__name__.removeprefix("doubt_"))
def test_prek_read_error_in_the_walk_is_one_error_and_keeps_every_archive(
    home, tmp_path, now, doubt
):
    root = tmp_path / "prek"
    held = archive(root, "a1", now)
    orphan = archive(root, "a3", now)
    venv = venv_in(root)
    link(venv, "lib/abs", held / "data")
    use(venv, now + 2 * DAY)
    with unlistable(doubt(root, venv, tmp_path, now)):
        chore(home, now, root=root)
        result = chore(home, now + 3 * DAY, root=root)
    assert result.returncode == 1, result.stderr
    assert held.exists() and orphan.exists()
    assert result.stderr.count(REFERENCES) == 1, result.stderr
    assert f"ERROR: prek: the {REFERENCES}" in result.stderr
    assert ", 1 errors" in result.stderr, result.stderr


@pytest.mark.posix  # mode bits: a directory that can be listed but not searched
@pytest.mark.parametrize("bucket", ["environments-v2", "archive-v0"])
def test_prek_entry_that_may_be_an_environment_keeps_every_archive(home, tmp_path, now, bucket):
    root = tmp_path / "prek"
    orphan = archive(root, "a3", now)
    with unlistable(make_environment(uv_dir(root), tmp_path, "env", bucket=bucket), 0o600):
        result = chore(home, now, root=root)
    assert result.returncode == 1 and ", 1 errors" in result.stderr, result.stderr
    assert result.stderr.count(REFERENCES) == 1 and orphan.exists()


def prek_context():
    errors = Errors()
    return SimpleNamespace(errors=errors, fail=errors.add)


def references_of(prekchore, root):
    ctx = prek_context()
    return prekchore.references(ctx, root, list_uv_cache(uv_dir(root), errors=ctx.errors))


@pytest.mark.posix  # realpath on Windows gives the spelling on disk
def test_prek_archive_named_in_another_spelling_is_a_doubt(
    home, tmp_path, monkeypatch, prekchore, capsys
):
    """A file system can find `A1` for the archive `a1`. The chore must not call `a1` an orphan."""
    root = tmp_path / "prek"
    archive(root, "a1", 0)
    venv = venv_in(root)
    link(venv, "lib/p", uv_dir(root) / "archive-v0" / "A1" / "data")
    monkeypatch.setattr(
        references, "canonical", os.path.realpath
    )  # the volume spells `A1` as given
    answer_lookups(monkeypatch, "A1", exists=False)
    assert references_of(prekchore, root) is not None  # a dangling link: no doubt
    answer_lookups(monkeypatch, "A1", exists=True)
    assert references_of(prekchore, root) is None
    assert capsys.readouterr().err.count(REFERENCES) == 1


@pytest.mark.macos
def test_prek_references_found_when_the_root_is_spelled_in_another_case(home, tmp_path, now):
    """prek writes links in the on-disk case. The config `root` may spell the cache differently."""
    real = tmp_path / "PrekCache"
    spelled = tmp_path / "prekcache"
    held = archive(real, "a1", now)
    orphan = archive(real, "a3", now)
    venv = venv_in(real)
    link(venv, "lib/abs", held / "data")
    use(venv, now + 2 * DAY)
    assert spelled.exists(), "the test volume must ignore case"
    result = nights(home, now, root=spelled)
    assert result.returncode == 0, result.stderr
    assert held.exists() and not orphan.exists()
    assert REFERENCES not in result.stderr


@pytest.mark.macos
def test_prek_link_to_a_directory_in_hooks_is_no_doubt_in_another_case(home, tmp_path, now):
    real = tmp_path / "PrekCache"
    orphan = archive(real, "a3", now)
    venv = venv_in(real)
    link(venv, "lib64", venv / "lib")  # an absolute link in the on-disk case
    (venv / "lib").mkdir()
    use(venv, now + 2 * DAY)
    assert (tmp_path / "prekcache").exists(), "the test volume must ignore case"
    result = nights(home, now, root=tmp_path / "prekcache")
    assert result.returncode == 0, result.stderr
    assert not orphan.exists()
    assert REFERENCES not in result.stderr


def test_prek_references_resolve_the_real_path_of_the_target(home, tmp_path, prekchore):
    """The cache and the target may be reached through a symlinked parent."""
    real = tmp_path / "real"
    held = archive(real / "prek", "a1", 0)
    venv = venv_in(real / "prek")
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    link(venv, "lib/p", alias / "prek" / "cache" / "uv" / "archive-v0" / "a1" / "data")
    relative(venv, "lib/q", held / "data")
    assert references_of(prekchore, real / "prek") == {held}
    through_alias = alias / "prek" / "cache" / "uv" / "archive-v0" / "a1"
    assert references_of(prekchore, alias / "prek") == {through_alias}
