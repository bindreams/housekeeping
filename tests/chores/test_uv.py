import errno
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest
from conftest import (
    CHORES,
    WINDOWS,
    Answer,
    answer_lookups,
    fake_tool,
    hold_lock,
    long_path,
    names_that_say_little,
    run_chore,
    simulate_now,
    stamp,
    unlistable,
)
from toolfixtures import naming_tool
from uvfixtures import (
    UV_VERSION,
    cached_environment,
    make_environment,
    make_git_package,
    make_sdist,
    make_wheel,
    pointers_below,
    share_file,
    write_link,
    write_pointer,
    write_pointer_file,
)

from housekeeping import config, platform, references
from housekeeping.errors import Errors
from housekeeping.inuse import InUseUnknown
from housekeeping.reap import Context
from housekeeping.units import children

DAY = 86400


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


def uv_with_version(tmp_path, version=UV_VERSION, code=0):
    """A uv that answers `--version` only: all that the chore asks when `root` is set."""
    answers = {("--version",): Answer(f"{version}\n", code=code)}
    return fake_tool(tmp_path / "bin" / "uv", answers)


def user_toml(home):
    """The user's uv.toml, where uv looks for it on this system."""
    return home / ("AppData/Roaming" if WINDOWS else ".config") / "uv" / "uv.toml"


def chore_env(home, at, env=None):
    """A blank system uv.toml hides the real /etc/xdg and /etc/uv from uv and the chore.

    On Windows nothing does, because `run_chore` passes no SYSTEMDRIVE.
    """
    system = home.parent / "system-config"
    write_toml(system / "uv" / "uv.toml", "")
    return {"XDG_CONFIG_DIRS": str(system), **simulate_now(at), **(env or {})}


def chore(home, cache, at, *, uv_exe=None, env=None, **keys):
    section = {"root": str(cache), **keys}
    if uv_exe is not None:
        section["executable"] = str(uv_exe)
    return run_chore("uv", home, {"chores": {"uv": section}}, chore_env(home, at, env))


# Fake cache trees -----


def link_archive(cache, group, link, archive_id="a1", version=0, write=write_pointer):
    """environments-v2/<group>/<link> -> archive-v<version>/<id>. Return (link, archive)."""
    archive = cache / f"archive-v{version}" / archive_id
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "pyvenv.cfg").write_text("home = x\n")
    directory = cache / "environments-v2" / group
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / link
    write(path, archive)
    return path, archive


def make_dir(path, name="data.msgpack"):
    """A directory with a file that uv takes for no pointer, wherever it is."""
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("x")
    return path


def stamp_tree(path, at):
    for top, dirs, files in os.walk(path, followlinks=False):
        for name in [*dirs, *files]:
            stamp(os.path.join(top, name), at)
    stamp(path, at)


def snapshot(root):
    found = {}
    for top, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = os.path.join(top, name)
            info = os.lstat(path)
            atime = (
                None if stat.S_ISDIR(info.st_mode) else info.st_atime_ns
            )  # a listing reads a dir
            found[path] = (info.st_mode, info.st_size, info.st_mtime_ns, atime)
    return found


def state_units(home):
    path = config.state_dir() / "uv.json"
    return json.loads(path.read_text())["units"] if path.exists() else None


# Real uv -----


@pytest.fixture
def find_links(tmp_path):
    directory = tmp_path / "find-links"
    make_wheel(directory, "foo")
    make_sdist(directory, "bar")
    return directory


def uv(cache, *args, cwd):
    command = ["uv", "--no-config", "--cache-dir", str(cache), "--offline", "--no-python-downloads"]
    command += args
    return subprocess.run(command, check=True, capture_output=True, text=True, cwd=cwd)


def make_env(cache, find_links, cwd, *packages, code="pass", link_mode=()):
    """Run `code` in a cached environment with the packages. Return its output."""
    withs = [part for package in packages for part in ("--with", package)]
    args = ["run", "--no-project", "--python", sys.executable, "--no-index", *link_mode]
    args += ["--find-links", str(find_links), *withs, "python", "-c", code]
    return uv(cache, *args, cwd=cwd).stdout.strip()


def venv_python(venv):
    return venv / ("Scripts/python.exe" if WINDOWS else "bin/python")


def make_venv(cache, find_links, venv, *packages, cwd):
    uv(cache, "venv", "--python", sys.executable, str(venv), cwd=cwd)
    python = str(venv_python(venv))
    args = ["pip", "install", "--python", python, "--no-index", "--find-links", str(find_links)]
    uv(cache, *args, *packages, cwd=cwd)


def imports(venv, module):
    command = [str(venv_python(venv)), "-c", f"import {module}; print({module}.VALUE)"]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def names(path):
    return sorted(p.name for p in path.iterdir()) if path.exists() else []


def bucket(cache, name):
    """The `<name>-v*` bucket that uv made. Its version changes between uv releases."""
    (found,) = cache.glob(f"{name}-v*")
    return found


@pytest.fixture
def cache(tmp_path):
    return tmp_path / "cache"


@pytest.fixture
def work(tmp_path):
    directory = tmp_path / "work"
    directory.mkdir()
    return directory


@pytest.mark.uv
def test_aged_cache_reaped_and_uv_recovers(home, cache, work, find_links, now):
    make_env(cache, find_links, work, "foo", "bar")
    make_venv(cache, find_links, work / "old", "foo", "bar", cwd=work)
    assert chore(home, cache, now).returncode == 0
    assert names(bucket(cache, "environments")) != []
    result = chore(home, cache, now + 15 * DAY)
    assert result.returncode == 0, result.stderr
    assert names(bucket(cache, "environments")) == []
    assert list(bucket(cache, "wheels").glob("*/*")) == []
    make_venv(cache, find_links, work / "new", "foo", "bar", cwd=work)
    assert imports(work / "new", "foo") == "1"
    assert imports(work / "old", "bar") == "1"


@pytest.mark.uv
def test_cached_environment_used_today_kept(home, cache, work, find_links, now):
    make_env(cache, find_links, work, "foo")
    assert chore(home, cache, now).returncode == 0
    (group,) = bucket(cache, "environments").iterdir()
    [(link, archive)] = pointers_below(group, cache).items()
    stamp_tree(archive, now + 15 * DAY - 3600)
    stamp(link, now + 15 * DAY - 3600)
    assert chore(home, cache, now + 15 * DAY).returncode == 0
    assert os.path.lexists(link) and archive.is_dir()
    make_env(cache, find_links, work, "foo")


@pytest.mark.uv
def test_archive_behind_fresh_wheel_pointer_kept(home, cache, work, find_links, now):
    make_venv(cache, find_links, work / "v", "foo", cwd=work)
    assert chore(home, cache, now).returncode == 0
    wheels = bucket(cache, "wheels")
    [(pointer, archive)] = pointers_below(wheels, cache).items()
    for parent in pointer.parents:
        if parent == wheels:
            break
        stamp(parent, now + 14 * DAY)
    stamp(pointer, now + 14 * DAY)
    result = chore(home, cache, now + 15 * DAY)
    assert result.returncode == 0, result.stderr
    assert os.path.lexists(pointer) and archive.is_dir()
    make_venv(cache, find_links, work / "v2", "foo", cwd=work)
    assert imports(work / "v2", "foo") == "1"


@pytest.mark.uv
def test_uv_installs_offline_from_the_archive_that_the_chore_kept(
    home, cache, work, find_links, now
):
    make_venv(cache, find_links, work / "v", "foo", cwd=work)
    [archive] = pointers_below(bucket(cache, "wheels"), cache).values()
    orphan = make_dir(bucket(cache, "archive") / "orphan")
    for each in (archive, orphan):  # old enough to go, unless a pointer names it
        stamp(each, now - 30 * DAY)
    result = chore(home, cache, now)
    assert result.returncode == 0 and "references are unknown" not in result.stderr
    assert not orphan.exists()  # so the chore did clean the archives
    module = archive / "foo" / "__init__.py"
    module.unlink()  # the venv may share the file
    module.write_text("VALUE = 7\n")  # the wheel itself has 1
    make_venv(cache, find_links, work / "v2", "foo", cwd=work)
    assert imports(work / "v2", "foo") == "7"


@pytest.mark.uv
def test_a_script_environment_of_uv_lets_an_unused_archive_go(home, cache, work, find_links, now):
    script = work / "tool.py"
    script.write_text(
        "# /// script\n# dependencies = ['foo']\n# ///\nimport foo\nprint(foo.VALUE)\n"
    )
    args = ["run", "--python", sys.executable, "--no-index", "--find-links", str(find_links)]
    assert uv(cache, *args, str(script), cwd=work).stdout == "1\n"
    [environment] = bucket(cache, "environments").glob("tool-*")
    assert (environment / "pyvenv.cfg").exists() and (environment / "CACHEDIR.TAG").exists()
    [held] = pointers_below(bucket(cache, "wheels"), cache).values()
    orphan = make_dir(bucket(cache, "archive") / "orphan")
    for archive in (held, orphan):
        stamp(archive, now - 30 * DAY)
    result = chore(home, cache, now)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert environment.exists() and held.exists() and not orphan.exists()
    assert uv(cache, *args, str(script), cwd=work).stdout == "1\n"
    result = chore(home, cache, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not environment.exists()
    assert uv(cache, *args, str(script), cwd=work).stdout == "1\n"


@pytest.mark.uv
def test_a_cached_environment_of_symlinks_works_offline_after_its_wheel_pointer_went(
    home, cache, work, find_links, now
):
    """`uv run --with` puts the environment into an archive. The flag is not visible to the chore."""
    link_mode = ("--link-mode", "symlink")

    def run():
        code = "import foo; print(foo.VALUE)"
        return make_env(cache, find_links, work, "foo", code=code, link_mode=link_mode)

    assert run() == "1"
    [(link, environment)] = pointers_below(bucket(cache, "environments"), cache).items()
    wheels = bucket(cache, "wheels")
    [(wheel, held)] = pointers_below(wheels, cache).items()
    [module] = environment.rglob("foo/__init__.py")
    assert module.resolve() == (held / "foo" / "__init__.py").resolve()
    orphan = make_dir(bucket(cache, "archive") / "orphan")
    for archive in (held, orphan):
        stamp(archive, now - 30 * DAY)
    assert chore(home, cache, now).returncode == 0
    later = now + 3 * DAY
    stamp(environment / "pyvenv.cfg", later)  # a use of the environment only
    for night in (later + 1, later + 2):  # the pointer goes, then an archive that it alone named
        result = chore(home, cache, night)
        assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not os.path.lexists(wheel) and not orphan.exists()
    assert os.path.lexists(link) and environment.exists() and held.exists()
    assert run() == "1"
    result = chore(home, cache, now + 40 * DAY)
    assert result.returncode == 0, result.stderr
    assert not os.path.lexists(link) and not environment.exists()


@pytest.mark.uv
def test_the_file_objects_of_uv_go_with_their_archives_and_uv_recovers(
    home, cache, work, find_links, now
):
    """`--preview` makes a uv before 0.14.0 share the files too."""
    make_wheel(find_links, "large", padding=5000)

    def install(venv):
        make_venv(cache, find_links, venv, "--preview", "large", cwd=work)
        assert imports(venv, "large") == "1"

    def run_nights(*days):
        """The pointer of a wheel goes one night before its archive."""
        for day in days:
            result = chore(home, cache, now + day * DAY)
            assert result.returncode == 0, result.stderr
            assert "unknown uv cache entry" not in result.stderr, result.stderr

    def objects():
        return [path for path in bucket(cache, "files").rglob("*") if path.is_file()]

    install(work / "old")
    made = objects()
    assert made and all(path.stat().st_nlink > 1 for path in made)
    run_nights(0)
    assert objects() == made
    install(work / "beside")  # from the kept archive
    shutil.rmtree(work / "beside")
    run_nights(15, 16)
    assert names(bucket(cache, "archive")) == []
    left = objects()  # Linux and Windows hard-link the venv, so its files still take the space
    assert all(path.stat().st_nlink > 1 for path in left)
    assert imports(work / "old", "large") == "1"
    install(work / "new")
    shutil.rmtree(work / "old")
    shutil.rmtree(work / "new")
    run_nights(40, 43, 44)
    assert names(bucket(cache, "archive")) == [] and objects() == []
    install(work / "again")


@pytest.mark.uv
def test_git_and_sdist_caches_reaped_and_uv_recovers(home, cache, work, find_links, now):
    requirement = make_git_package(work / "git", "baz")
    uv(cache, "venv", "--python", sys.executable, str(work / "v"), cwd=work)
    python = str(venv_python(work / "v"))
    args = ["pip", "install", "--python", python, "--no-index", "--find-links", str(find_links)]
    uv(cache, *args, "bar", requirement, cwd=work)
    git_cache = bucket(cache, "git")
    assert names(git_cache / "checkouts") and names(git_cache / "db")
    first = chore(home, cache, now)
    assert first.returncode == 0 and "references are unknown" not in first.stderr
    result = chore(home, cache, now + 15 * DAY)
    assert result.returncode == 0, result.stderr
    assert names(git_cache / "checkouts") == [] and names(git_cache / "db") == []
    assert list(bucket(cache, "sdists").glob("*/*")) == []
    make_venv(cache, find_links, work / "new", "bar", cwd=work)
    assert imports(work / "new", "bar") == "1"


@pytest.mark.uv
def test_default_root_ignores_private_uv_cache_dir(home, tmp_path, now):
    default = Path(
        subprocess.run(
            ["uv", "--no-config", "cache", "dir"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    assert default.is_relative_to(home)  # else the test writes into a real cache
    private = tmp_path / "private"
    stale = make_dir(default / "builds-v0" / "x")
    other = make_dir(private / "builds-v0" / "y")
    env = {"UV_CACHE_DIR": str(private)}
    for at in (now, now + 3 * DAY):
        result = run_chore("uv", home, None, chore_env(home, at, env))
        assert result.returncode == 0, result.stderr
    assert not stale.exists() and other.exists()


# Fake trees: no uv needed -----


def test_unknown_entry_logged(home, cache, tmp_path, now):
    (cache / "mystery").mkdir(parents=True)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0
    assert "unknown uv cache entry mystery" in result.stderr
    assert (cache / "mystery").exists()


def test_busy_lock_skips(home, cache, tmp_path, now):
    unit = make_dir(cache / "builds-v0" / "x")
    stamp_tree(unit, now - 5 * DAY)
    state = config.state_dir() / "uv.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"version": 1, "units": {str(unit): now - 5 * DAY}, "extras": {}}))
    exe = uv_with_version(tmp_path).path
    (cache / ".lock").write_text("")
    with hold_lock(cache / ".lock"):
        result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0
    assert "kept: uv is in use" in result.stderr
    assert unit.exists() and state_units(home) == {str(unit): now - 5 * DAY}
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0 and not unit.exists()  # the idle history survived the busy night


def test_env_group_deleted_together(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l")
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    assert os.path.lexists(link) and archive.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not os.path.lexists(link) and not archive.exists()


def test_emptied_env_group_dir_removed(home, cache, tmp_path, now):
    stale, stale_archive = link_archive(cache, "g1", "l", "a1")
    fresh, fresh_archive = link_archive(cache, "g2", "l", "a2")
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(fresh_archive, now + 3 * DAY)
    stamp(fresh, now + 3 * DAY)
    result = chore(home, cache, now + 3 * DAY + 1, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not stale.parent.exists() and not stale_archive.exists()
    assert fresh.parent.exists() and fresh_archive.exists()


# Build locks -----


def build_lock(link):
    """The `<link>.lock` that uv 0.13.8+ leaves beside an environment link it built."""
    lock = link.with_name(f"{link.name}.lock")
    lock.write_text("")
    return lock


def test_env_group_with_its_build_lock_is_removed(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l")
    build_lock(link)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and not archive.exists()


def test_build_lock_is_paired_with_its_link_by_name(home, cache, tmp_path, now):
    stale, _ = link_archive(cache, "g", "a", "a1")
    fresh, fresh_archive = link_archive(cache, "g", "a-b", "a2")  # lists between `a` and `a.lock`
    build_lock(stale)
    build_lock(fresh)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(fresh_archive, now + 3 * DAY)
    stamp(fresh, now + 3 * DAY)
    result = chore(home, cache, now + 3 * DAY + 1, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert names(stale.parent) == ["a-b", "a-b.lock"]


@pytest.mark.parametrize("env", [{}, {"UV_LINK_MODE": "symlink"}], ids=["copy", "symlink"])
def test_lone_build_lock_is_an_idle_unit(home, cache, tmp_path, now, env):
    group = cache / "environments-v2" / "g"
    group.mkdir(parents=True)
    lock = group / "h.lock"
    lock.write_text("")
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe, env=env).returncode == 0
    assert lock.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe, env=env)
    assert result.returncode == 0, result.stderr
    assert not group.exists()


def test_orphan_archive_ages_out_after_pointer_gone(home, cache, tmp_path, now):
    archive = make_dir(cache / "archive-v0" / "a1")
    stamp(archive, now)
    pointer_dir = make_dir(cache / "wheels-v7" / "index" / "h")
    pointer = pointer_dir / "foo-1.0"
    write_pointer(pointer, archive)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert not pointer_dir.exists() and archive.exists()
    assert chore(home, cache, now + 13 * DAY, uv_exe=exe).returncode == 0
    assert archive.exists()
    assert chore(home, cache, now + 15 * DAY, uv_exe=exe).returncode == 0
    assert not archive.exists()


def test_known_root_entries_skipped(home, cache, tmp_path, now):
    cache.mkdir()
    for name in (".lock", ".gitignore", "CACHEDIR.TAG"):
        (cache / name).write_text("")
    lock = make_dir(cache / "git-v1" / "locks", "h")
    checkout = make_dir(cache / "git-v1" / "checkouts" / "h")
    database = make_dir(cache / "git-v1" / "db" / "h")
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 3 * DAY):
        result = chore(home, cache, at, uv_exe=exe)
        assert result.returncode == 0 and "unknown" not in result.stderr
    assert lock.exists() and (cache / "CACHEDIR.TAG").exists() and (cache / ".gitignore").exists()
    assert not checkout.exists() and not database.exists()


def test_tmp_entries_are_idle_units(home, cache, tmp_path, now):
    root_tmp = make_dir(cache / ".tmpABC")
    build_tmp = make_dir(cache / "builds-v0" / ".tmpXYZ")
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    chore(home, cache, now + 1 * DAY, uv_exe=exe)
    assert root_tmp.exists() and build_tmp.exists()
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert not root_tmp.exists() and not build_tmp.exists()


@pytest.mark.parametrize(
    "version",
    [
        "uv 0.12.22",
        "uv 0.12.22 (abc 2026-01-01)",
        "uv banana",
        "",
        "uv 0.13.1garbage",
        "uv 0.13.1 x",
    ],
)
def test_old_uv_version_refused(home, cache, tmp_path, now, version):
    unit = make_dir(cache / "builds-v0" / "x")
    exe = uv_with_version(tmp_path, version).path
    for at in (now, now + 3 * DAY):
        result = chore(home, cache, at, uv_exe=exe)
        assert result.returncode == 1
    assert unit.exists()


def test_missing_and_failing_uv_are_errors(home, cache, tmp_path, now):
    unit = make_dir(cache / "builds-v0" / "x")
    for exe in (tmp_path / "nope", uv_with_version(tmp_path, code=3).path):
        for at in (now, now + 3 * DAY):
            assert chore(home, cache, at, uv_exe=exe).returncode == 1
    assert unit.exists()


def test_cache_root_that_is_a_regular_file_is_an_error(home, tmp_path, now):
    root = tmp_path / "cache-file"
    root.write_text("x")
    result = chore(home, root, now, uv_exe=uv_with_version(tmp_path).path)
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1 and root.read_text() == "x"
    assert f"{root} is not a directory" in result.stderr


def test_reported_cache_root_that_is_a_regular_file_is_an_error(home, tmp_path, now):
    root = tmp_path / "cache-file"
    root.write_text("x")
    exe = naming_tool(tmp_path / "bin" / "uv", "uv", root).path
    env = chore_env(home, now)
    result = run_chore("uv", home, {"chores": {"uv": {"executable": str(exe)}}}, env)
    assert result.returncode == 1 and root.read_text() == "x"
    assert f"{root} is not a directory" in result.stderr


@pytest.mark.parametrize("printed", ["", "relative/cache"], ids=["empty", "relative"])
def test_uv_cache_dir_output_must_be_an_absolute_path(home, tmp_path, monkeypatch, now, printed):
    """An empty line would make the working directory the cache root."""
    cwd = make_dir(tmp_path / "cwd" / "builds-v0" / "x").parent.parent
    make_dir(cwd / "relative" / "cache" / "builds-v0" / "y")
    monkeypatch.chdir(cwd)
    exe = naming_tool(tmp_path / "bin" / "uv", "uv", printed).path
    for at in (now, now + 3 * DAY):
        env = chore_env(home, at)
        result = run_chore("uv", home, {"chores": {"uv": {"executable": str(exe)}}}, env)
        assert result.returncode == 1, result.stderr
        assert "not an absolute path" in result.stderr
    assert sorted(path.name for path in cwd.iterdir()) == ["builds-v0", "relative"]
    assert (cwd / "builds-v0" / "x").exists() and (
        cwd / "relative" / "cache" / "builds-v0" / "y"
    ).exists()


# Skipped symlinks and single listing -----

SKIPPED_BUCKETS = [
    "builds-v0", "git-v0", "interpreter-v0", "python-v0", "binaries-v0", "osv-v0",
    "archive-v0", "simple-v0", "flat-index-v0",
]  # fmt: skip


@pytest.mark.parametrize("name", SKIPPED_BUCKETS)
def test_symlinked_bucket_is_skipped_and_warned_once(home, cache, tmp_path, now, name):
    stale = make_dir(tmp_path / "elsewhere" / "a" / "b")
    stamp_tree(tmp_path / "elsewhere", now - 100 * DAY)
    cache.mkdir()
    (cache / name).symlink_to(tmp_path / "elsewhere")
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    result = chore(home, cache, now + 20 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert stale.exists()
    assert result.stderr.count(f"{cache / name} is a symlink, so the chore skips it") == 1
    assert f"unknown uv cache entry {name}" not in result.stderr


def test_a_failing_root_scan_is_one_error(home, cache, tmp_path, now):
    make_dir(cache / "builds-v0" / "x")
    with unlistable(cache, 0o300):  # the listing fails, the lock file can still open
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 1
    assert "freed 0 bytes in 0 units, 1 errors" in result.stderr, result.stderr


def test_a_failing_archive_bucket_scan_is_one_error(home, cache, tmp_path, now):
    make_dir(cache / "archive-v0" / "a1")
    with unlistable(cache / "archive-v0", 0o300):
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 1
    assert "freed 0 bytes in 0 units, 1 errors" in result.stderr, result.stderr


def symlink_mode_env(mode, home):
    if mode == "env":
        return {"UV_LINK_MODE": "symlink"}
    toml = user_toml(home)
    toml.parent.mkdir(parents=True)
    toml.write_text('link-mode = "symlink"\n')
    return {}


@pytest.mark.parametrize("mode", ["env", "uv.toml"])
def test_symlink_link_mode_keeps_all_archives(home, cache, tmp_path, now, mode):
    link, group_archive = link_archive(cache, "g", "l", "a1")
    orphan = make_dir(cache / "archive-v0" / "a2")
    stamp(orphan, now - 30 * DAY)
    build = make_dir(cache / "builds-v0" / "x")
    env = symlink_mode_env(mode, home)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 20 * DAY):
        result = chore(home, cache, at, uv_exe=exe, env=env)
        assert result.returncode == 0, result.stderr
    assert "kept every archive" in result.stderr
    assert os.path.lexists(link) and group_archive.exists() and orphan.exists()
    assert not build.exists()


@pytest.mark.parametrize(
    "text",
    ["link-mode = = =", "[[[\n", "a = " + "[" * 200000, "a = " + "9" * 5000],
    ids=["garbage", "bad-table", "deeply-nested", "5000-digit-integer"],
)
def test_unparsable_uv_toml_means_symlink_mode(home, cache, tmp_path, now, text):
    orphan = make_dir(cache / "archive-v0" / "a2")
    toml = user_toml(home)
    write_toml(toml, text)
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    result = chore(home, cache, now + 20 * DAY, uv_exe=exe)
    assert result.returncode == 0
    assert orphan.exists()
    assert result.stderr.count("WARNING") == 1 and str(toml) in result.stderr


def test_bom_uv_toml_parses(home, uvchore):
    toml = user_toml(home)
    toml.parent.mkdir(parents=True)
    toml.write_bytes(b'\xef\xbb\xbflink-mode = "copy"\n')
    assert uvchore.symlink_link_mode() is False
    toml.write_bytes(b'\xef\xbb\xbf[pip]\nlink-mode = "symlink"\n')
    assert uvchore.symlink_link_mode() is True


def test_oversized_uv_toml_is_a_warning_and_symlink_mode(home, uvchore, capsys):
    toml = user_toml(home)
    write_toml(toml, 'link-mode = "copy"\n' + "# padding\n" * 10000)
    assert toml.stat().st_size > uvchore.MAX_CONFIG_BYTES
    assert uvchore.symlink_link_mode() is True
    err = capsys.readouterr().err
    assert err.count("WARNING") == 1 and str(toml) in err


def test_reading_uv_toml_keeps_its_atime(home, uvchore):
    toml = user_toml(home)
    write_toml(toml, 'link-mode = "copy"\n')
    os.utime(toml, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(toml).st_atime_ns
    assert uvchore.symlink_link_mode() is False
    assert os.stat(toml).st_atime_ns == before


@pytest.mark.parametrize(
    "variable",
    ["UV_CONFIG_FILE", pytest.param("XDG_CONFIG_DIRS", marks=pytest.mark.posix)],  # not on Windows
)
def test_unreadable_uv_toml_means_symlink_mode(
    home, tmp_path, monkeypatch, uvchore, capsys, variable
):
    toml = tmp_path / "conf" / "uv" / "uv.toml"
    write_toml(toml, 'link-mode = "copy"\n')
    value = str(toml) if variable == "UV_CONFIG_FILE" else str(tmp_path / "conf")
    monkeypatch.setenv(variable, value)
    with unlistable(toml):
        assert uvchore.symlink_link_mode() is True
    assert str(toml) in capsys.readouterr().err


def test_uv_toml_that_is_a_directory_means_symlink_mode(home, uvchore):
    (user_toml(home)).mkdir(parents=True)
    assert uvchore.symlink_link_mode() is True


@pytest.mark.parametrize(
    "variable, value",
    [
        # uv on Windows does not read XDG_CONFIG_DIRS.
        pytest.param("XDG_CONFIG_DIRS", "rel", marks=pytest.mark.posix),
        pytest.param("XDG_CONFIG_DIRS", "/nonexistent-a:rel/dir", marks=pytest.mark.posix),
        ("UV_CONFIG_FILE", "rel.toml"),
        pytest.param("UV_CONFIG_FILE", "/no-drive.toml", marks=pytest.mark.windows),
    ],
)
def test_relative_config_path_means_symlink_mode(
    home, monkeypatch, uvchore, capsys, variable, value
):
    monkeypatch.setenv(variable, value)
    assert uvchore.symlink_link_mode() is True
    assert capsys.readouterr().err.count("WARNING") == 1


def test_archive_shared_by_two_links_is_not_in_a_group(home, cache, tmp_path, now):
    _, archive = link_archive(cache, "g", "l", "a1")
    other = cache / "wheels-v7" / "index" / "h"
    other.mkdir(parents=True)
    write_pointer(other / "p", archive)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert archive.exists() and not other.exists()


@pytest.mark.parametrize("mode", ["copy", "symlink"])
def test_the_file_objects_of_an_archive_go_with_it_and_unused_ones_in_every_link_mode(
    home, cache, tmp_path, now, mode
):
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    write_pointer(make_dir(cache / "wheels-v7" / "index" / "h") / "p", held)
    of_held, of_orphan = share_file(held), share_file(orphan)
    unused = share_file(make_dir(cache / "archive-v0" / "gone"))
    shutil.rmtree(cache / "archive-v0" / "gone")
    for archive in (held, orphan):
        stamp(archive, now - 30 * DAY)
    result = chore(
        home, cache, now, uv_exe=uv_with_version(tmp_path).path, env={"UV_LINK_MODE": mode}
    )
    assert result.returncode == 0, result.stderr
    assert held.exists() and of_held.exists() and not unused.exists()
    assert orphan.exists() is of_orphan.exists() is (mode == "symlink")
    assert "unknown uv cache entry" not in result.stderr


def test_a_doubt_about_the_references_keeps_no_unused_file_object(home, cache, tmp_path, now):
    archive = old_archive(cache, "a1", now)
    of_archive, unused = share_file(archive), share_file(make_dir(cache / "archive-v0" / "gone"))
    shutil.rmtree(cache / "archive-v0" / "gone")
    (cache / "sdists-v10").symlink_to(tmp_path / "missing")
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert "references are unknown" in result.stderr
    assert archive.exists() and of_archive.exists() and not unused.exists()


def test_a_dry_run_gives_the_numbers_of_a_real_run(home, cache, tmp_path, now):
    """The environment, its archive and the object share one file, and all three go."""
    _, archive = link_archive(cache, "g", "h", "a1")
    orphan = old_archive(cache, "a2", now)
    for each in (archive, orphan):
        share_file(each)
    environment = make_environment(cache, tmp_path)
    os.link(archive / "module.so", environment / "lib" / "module.so")
    exe = uv_with_version(tmp_path).path
    stamp(orphan, now)
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    later = {"at": now + 20 * DAY, "uv_exe": exe}
    totals = []
    for env in ({"HOUSEKEEPING_DRY_RUN": "1"}, {}):
        result = chore(home, cache, **later, env=env)
        assert result.returncode == 0, result.stderr
        [total] = [
            line for line in result.stderr.splitlines() if " in " in line and "units," in line
        ]
        totals.append(total.split(" ", 1)[1].removeprefix("would free ").removeprefix("freed "))
    assert totals[0] == totals[1] and not totals[0].startswith("0 bytes"), totals
    assert not list(cache.glob("files-v0/*"))


def test_uv_dry_run_changes_nothing(home, cache, tmp_path, now):
    link, _ = link_archive(cache, "g", "l", "a1")
    orphan = make_dir(cache / "archive-v0" / "a2")
    stamp(orphan, now - 30 * DAY)
    build = make_dir(cache / "builds-v0" / "x")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h", "p.whl")
    write_pointer(pointer / "ptr", orphan)
    for path in (cache / "archive-v0" / "a1", pointer, build):
        stamp_tree(path, now - 1 * DAY)  # atime >= mtime: a reset would show
    state = config.state_dir() / "uv.json"
    state.parent.mkdir(parents=True)
    old = {str(p): now - 5 * DAY for p in (link, build, pointer)}
    state.write_text(json.dumps({"version": 1, "units": old, "extras": {}}))
    before, state_before = snapshot(cache), state.read_text()
    result = chore(
        home,
        cache,
        now + 20 * DAY,
        uv_exe=uv_with_version(tmp_path).path,
        env={"HOUSEKEEPING_DRY_RUN": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert str(pointer) in result.stderr and "would delete" in result.stderr
    assert snapshot(cache) == before and state.read_text() == state_before
    assert not (cache / ".lock").exists()


# Link mode sources -----


@pytest.fixture
def uvchore(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("uv_chore", CHORES / "uv.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("SYSTEMDRIVE", str(tmp_path / "no-drive"))
    monkeypatch.setattr(module, "SYSTEM_CONFIG_DIR", tmp_path / "no-etc")
    monkeypatch.setattr(module, "DEFAULT_XDG_CONFIG_DIRS", str(tmp_path / "no-etc-xdg"))
    return module


def write_toml(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


SYMLINK = 'link-mode = "symlink"\n'
PIP_SYMLINK = '[pip]\nlink-mode = "symlink"\n'


def test_link_mode_unset(home, uvchore):
    assert uvchore.symlink_link_mode() is False


@pytest.mark.parametrize("text", [SYMLINK, PIP_SYMLINK], ids=["top", "pip"])
@pytest.mark.parametrize(
    "source",
    [
        "user",
        # uv on Windows reads neither an XDG variable nor /etc.
        pytest.param("xdg-home", marks=pytest.mark.posix),
        pytest.param("xdg-dirs", marks=pytest.mark.posix),
        pytest.param("default-etc", marks=pytest.mark.posix),
        pytest.param("etc", marks=pytest.mark.posix),
        pytest.param("system-drive", marks=pytest.mark.windows),
        "file",
    ],
)
def test_link_mode_from_each_config_file(home, tmp_path, monkeypatch, uvchore, source, text):
    if source == "user":
        write_toml(user_toml(home), text)
    elif source == "xdg-home":
        write_toml(tmp_path / "xdg" / "uv" / "uv.toml", text)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    elif source == "xdg-dirs":
        write_toml(tmp_path / "d2" / "uv" / "uv.toml", text)
        dirs = f"{tmp_path / 'd1'}:{tmp_path / 'd2'}"
        monkeypatch.setenv("XDG_CONFIG_DIRS", dirs)
    elif source == "default-etc":
        write_toml(tmp_path / "etc-xdg" / "uv" / "uv.toml", text)
        monkeypatch.setattr(uvchore, "DEFAULT_XDG_CONFIG_DIRS", str(tmp_path / "etc-xdg"))
    elif source == "etc":
        write_toml(tmp_path / "etc" / "uv" / "uv.toml", text)
        monkeypatch.setattr(uvchore, "SYSTEM_CONFIG_DIR", tmp_path / "etc")
    elif source == "system-drive":
        write_toml(tmp_path / "drive" / "ProgramData" / "uv" / "uv.toml", text)
        monkeypatch.setenv("SYSTEMDRIVE", str(tmp_path / "drive"))
    else:
        write_toml(tmp_path / "x.toml", text)
        monkeypatch.setenv("UV_CONFIG_FILE", str(tmp_path / "x.toml"))
    assert uvchore.symlink_link_mode() is True


def test_link_mode_ignores_relative_xdg_home_and_copy_value(home, tmp_path, monkeypatch, uvchore):
    monkeypatch.chdir(tmp_path)
    write_toml(tmp_path / "rel" / "uv" / "uv.toml", SYMLINK)
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel")
    assert uvchore.symlink_link_mode() is False
    monkeypatch.delenv("XDG_CONFIG_HOME")
    write_toml(user_toml(home), 'link-mode = "copy"\n[pip]\nlink-mode = "copy"\n')
    assert uvchore.symlink_link_mode() is False


def test_config_places_on_windows(monkeypatch, uvchore, tmp_path):
    """SYSTEMDRIVE has no separator: `C:ProgramData` would be relative."""
    monkeypatch.setenv("APPDATA", "C:\\Users\\x\\Roaming")
    user = PureWindowsPath(uvchore.user_config("win32"))
    assert user == PureWindowsPath("C:\\Users\\x\\Roaming\\uv\\uv.toml")
    monkeypatch.setattr(os.path, "isfile", lambda path: True)
    monkeypatch.setenv("SYSTEMDRIVE", "C:")
    system = PureWindowsPath(uvchore.system_config("win32"))
    assert system == PureWindowsPath("C:\\ProgramData\\uv\\uv.toml") and system.is_absolute()
    monkeypatch.delenv("SYSTEMDRIVE")
    assert uvchore.system_config("win32") is None


def test_no_xdg_variable_counts_on_windows(tmp_path, monkeypatch, uvchore):
    write_toml(tmp_path / "uv" / "uv.toml", SYMLINK)
    for name in ("XDG_CONFIG_HOME", "XDG_CONFIG_DIRS"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("APPDATA", "C:\\Roaming")
    assert uvchore.user_config("win32").parts[-3:] != (tmp_path.name, "uv", "uv.toml")
    monkeypatch.delenv("SYSTEMDRIVE")
    assert uvchore.system_config("win32") is None


@pytest.mark.parametrize("name, value", [("APPDATA", "rel"), ("SYSTEMDRIVE", "")])
def test_a_relative_config_place_on_windows_is_an_error(monkeypatch, uvchore, name, value):
    """uv takes it from its working directory, which the chore cannot know."""
    monkeypatch.setenv(name, value)
    place = uvchore.user_config if name == "APPDATA" else uvchore.system_config
    with pytest.raises(ValueError, match=name):
        place("win32")


@pytest.mark.windows
@pytest.mark.parametrize("value", [None, ""])
def test_without_appdata_the_user_config_is_in_the_known_roaming_folder(
    tmp_path, monkeypatch, uvchore, value
):
    roaming = tmp_path / "known-roaming"
    monkeypatch.setenv("WIN_PD_OVERRIDE_APPDATA", str(roaming))  # what the system would say
    monkeypatch.delenv("APPDATA") if value is None else monkeypatch.setenv("APPDATA", value)
    assert uvchore.user_config() == roaming / "uv" / "uv.toml"
    write_toml(roaming / "uv" / "uv.toml", SYMLINK)
    assert uvchore.symlink_link_mode() is True


@pytest.mark.windows
def test_a_relative_appdata_means_symlink_mode(monkeypatch, uvchore, capsys):
    monkeypatch.setenv("APPDATA", "rel")
    assert uvchore.symlink_link_mode() is True
    assert capsys.readouterr().err.count("WARNING") == 1


@pytest.mark.windows
@pytest.mark.parametrize("place", ["user", "system", None])
def test_a_config_place_on_windows_decides_for_an_unused_archive(home, cache, tmp_path, now, place):
    orphan = make_dir(cache / "archive-v0" / "a1")
    stamp(orphan, now - 30 * DAY)
    drive = tmp_path / "drive"
    if place == "user":
        write_toml(user_toml(home), SYMLINK)
    elif place == "system":
        write_toml(drive / "ProgramData" / "uv" / "uv.toml", SYMLINK)
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe, env={"SYSTEMDRIVE": str(drive)})
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert orphan.exists() is (place is not None)
    assert "etc" not in result.stderr


def test_pip_link_mode_keeps_all_archives(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a2")
    write_toml(user_toml(home), PIP_SYMLINK)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 20 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert orphan.exists()


# Pointer files -----


def test_an_archive_stays_while_only_a_pointer_file_names_it(home, cache, tmp_path, now):
    held, orphan = (make_dir(cache / "archive-v0" / name) for name in ("a1", "a2"))
    for archive in (held, orphan):
        stamp(archive, now - 30 * DAY)
    pointer = make_dir(cache / "wheels-v7" / "index" / "h") / "foo-1.0-py3-none-any"
    write_pointer_file(pointer, held)
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert held.exists() and not orphan.exists()
    pointer.unlink()
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not held.exists()


def test_an_idle_pointer_file_goes_with_its_archive_and_its_lock(home, cache, tmp_path, now):
    pointer, archive = link_archive(cache, "g", "h", write=write_pointer_file)
    build_lock(pointer)
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    assert pointer.exists() and archive.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not pointer.parent.exists() and not archive.exists()
    assert "in 1 units, 0 errors" in result.stderr


def warnings_of(result):
    return [line for line in result.stderr.splitlines() if "WARNING" in line]


@pytest.mark.parametrize("where", ["h", "h/p"])
def test_a_half_written_file_in_a_pointer_bucket_keeps_every_archive_until_it_goes(
    home, cache, tmp_path, now, where
):
    orphan = make_dir(cache / "archive-v0" / "a1")
    stamp(orphan, now - 30 * DAY)
    index = cache / "wheels-v7" / "index"
    half = index / where
    half.parent.mkdir(parents=True)
    half.write_bytes(b"")
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        assert half.exists()
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        [warning] = warnings_of(result)
        assert "the archive references are unknown" in warning and str(half) in warning
        assert orphan.exists()
        assert str(index / "h") in state_units(home) or night != now
    assert names(index) == []
    result = chore(home, cache, now + 4 * DAY, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == []
    assert not orphan.exists()


@pytest.mark.parametrize("locked", [False, True])
def test_a_half_written_environment_goes_with_its_lock_and_frees_the_archives(
    home, cache, tmp_path, now, locked
):
    orphan = make_dir(cache / "archive-v0" / "a1")
    stamp(orphan, now - 30 * DAY)
    group = cache / "environments-v2" / "g"
    group.mkdir(parents=True)
    half = group / "h"
    half.write_bytes(b"archive-v0/")
    if locked:
        build_lock(half)
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        assert half.exists()
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        [warning] = warnings_of(result)
        assert "the archive references are unknown" in warning and str(half) in warning
        assert orphan.exists()
    assert "in 1 units, 0 errors" in result.stderr
    assert not group.exists()
    result = chore(home, cache, now + 4 * DAY, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == []
    assert not orphan.exists()


def test_a_half_written_environment_goes_in_symlink_mode(home, cache, tmp_path, now):
    pointer, archive = link_archive(cache, "g", "a", write=write_pointer_file)
    half = pointer.with_name("h")
    half.write_bytes(b"")
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        assert half.exists()
        result = chore(home, cache, night, uv_exe=exe, env={"UV_LINK_MODE": "symlink"})
        assert result.returncode == 0, result.stderr
    assert not half.exists() and pointer.exists() and archive.exists()


def test_a_ds_store_in_an_environment_group_is_no_unit_and_no_doubt(home, cache, tmp_path, now):
    pointer, _ = link_archive(cache, "g", "h", write=write_pointer_file)
    store = pointer.with_name(".DS_Store")
    store.write_bytes(b"x")
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0 and warnings_of(result) == []
    assert not pointer.exists() and store.exists()


def test_a_pointer_file_that_cannot_be_read_keeps_every_archive(home, cache, tmp_path, now):
    pointer, archive = link_archive(cache, "g", "h", write=write_pointer_file)
    orphan = make_dir(cache / "archive-v0" / "a2")
    for each in (archive, orphan):
        stamp(each, now - 30 * DAY)
    with unlistable(pointer):
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 1 and ", 1 errors" in result.stderr, result.stderr
    assert archive.exists() and orphan.exists()


# Virtual environments in the environments bucket -----


def old_archive(cache, name, now):
    archive = make_dir(cache / "archive-v0" / name)
    stamp(archive, now - 30 * DAY)
    return archive


both = pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])


@both
def test_an_environment_does_not_keep_an_archive_that_nothing_names(
    home, cache, tmp_path, now, finished
):
    environment = make_environment(cache, tmp_path, finished=finished)
    orphan = old_archive(cache, "a1", now)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists() and environment.exists()


def test_an_environment_without_its_tag_is_one_too(home, cache, tmp_path, now):
    """uv removes pyvenv.cfg last, so a removal that was cut short leaves it alone or with links."""
    environment = make_environment(cache, tmp_path)
    (environment / "CACHEDIR.TAG").unlink()
    orphan = old_archive(cache, "a1", now)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists() and environment.exists()


@both
@pytest.mark.parametrize("target", ["", "data.msgpack"], ids=["archive", "file"])
def test_a_link_from_an_environment_into_an_archive_keeps_the_archive(
    home, cache, tmp_path, now, finished, target
):
    environment = make_environment(cache, tmp_path, finished=finished)
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    (environment / "lib" / "site-packages" / "foo").symlink_to(
        held / target, target_is_directory=not target
    )
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists()


@both
def test_an_archive_stays_for_an_environment_when_its_idle_pointer_goes(
    home, cache, tmp_path, now, finished
):
    """The pointer and the archive are one unit only while nothing else names the archive."""
    environment = make_environment(cache, tmp_path, finished=finished)
    pointer, archive = link_archive(cache, "g", "h")
    (environment / "lib" / "site-packages" / "foo").symlink_to(archive, target_is_directory=True)
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    stamp(environment / "CACHEDIR.TAG", now + 3 * DAY)  # a use of the environment only
    stamp(archive, now - 30 * DAY)
    result = chore(home, cache, now + 3 * DAY + 1, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not os.path.lexists(pointer)
    assert environment.exists() and archive.exists()


@both
@pytest.mark.parametrize("env", [{}, {"UV_LINK_MODE": "symlink"}], ids=["copy", "symlink"])
def test_an_idle_environment_goes_as_one_unit(home, cache, tmp_path, now, finished, env):
    environment = make_environment(cache, tmp_path, finished=finished)
    exe = uv_with_version(tmp_path).path
    for night in (now, now + DAY):
        assert chore(home, cache, night, uv_exe=exe, env=env).returncode == 0
        assert environment.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe, env=env)
    assert result.returncode == 0, result.stderr
    assert names(environment.parent) == [] and "in 1 units, 0 errors" in result.stderr


@both
@pytest.mark.parametrize("place", ["beside the cache", "above the cache"])
def test_a_link_from_an_environment_to_a_directory_outside_the_cache_keeps_no_archive(
    home, cache, tmp_path, now, finished, place
):
    environment = make_environment(cache, tmp_path, finished=finished)
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    packages = environment / "lib" / "site-packages"
    (packages / "held").symlink_to(held, target_is_directory=True)
    target = cache.parent if place == "above the cache" else make_dir(tmp_path / "elsewhere")
    (packages / "foo").symlink_to(target, target_is_directory=True)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert environment.exists() and held.exists() and not orphan.exists()


@both
@pytest.mark.parametrize("place", ["root", "bucket", "other environment", "archives"])
def test_a_link_from_an_environment_to_a_directory_of_the_cache_keeps_every_archive_until_it_goes(
    home, cache, tmp_path, now, finished, place
):
    environment = make_environment(cache, tmp_path, finished=finished)
    orphan = old_archive(cache, "a1", now)
    target = {
        "root": cache,
        "bucket": cache / "wheels-v7" / "index" / "h",
        "other environment": cache / "environments-v2" / "other-3c4d",
        "archives": cache / "archive-v0",
    }[place]
    if place == "other environment":
        make_environment(cache, tmp_path, target.name)
    elif place == "bucket":
        make_dir(target)
    link = environment / "lib" / "site-packages" / "foo"
    link.symlink_to(target, target_is_directory=True)
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        assert environment.exists()
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        [warning] = warnings_of(result)
        assert "the archive references are unknown" in warning and str(link) in warning
        assert orphan.exists()
    assert not environment.exists()
    result = chore(home, cache, now + 4 * DAY, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists()


@pytest.mark.macos  # its file system ignores case
def test_a_link_to_an_archive_in_another_case_keeps_the_archive(home, cache, tmp_path, now):
    environment = make_environment(cache, tmp_path)
    held = old_archive(cache, "a1", now)
    link = environment / "lib" / "site-packages" / "foo"
    link.symlink_to(f"{os.path.realpath(cache).upper()}/archive-v0/a1", target_is_directory=True)
    assert link.samefile(held)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0, result.stderr
    assert held.exists()


@pytest.mark.posix  # mode bits: on Windows, the handle that denies a read denies the delete too
def test_an_unreadable_directory_keeps_the_archives_until_its_environment_goes(
    home, cache, tmp_path, now
):
    environment = make_environment(cache, tmp_path)
    orphan = old_archive(cache, "a1", now)
    make_dir(environment / "lib" / "hidden").chmod(0)
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 3 * DAY):
        assert environment.exists()
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 1 and "references are unknown" in result.stderr
        assert orphan.exists()
    assert not environment.exists()
    result = chore(home, cache, now + 4 * DAY, uv_exe=exe)
    assert result.returncode == 0 and not orphan.exists()


@pytest.mark.parametrize("bucket", ["environments-v2", "archive-v0"])
def test_a_link_from_an_environment_that_reaches_an_archive_through_another_keeps_every_archive(
    home, cache, tmp_path, now, bucket
):
    environment = make_environment(cache, tmp_path, "env", bucket=bucket)
    held = old_archive(cache, "a1", now)
    alias = tmp_path / "alias.py"
    alias.symlink_to(held / "data.msgpack")
    link = environment / "lib" / "site-packages" / "foo.py"
    link.symlink_to(alias)
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    [warning] = warnings_of(result)
    assert "the archive references are unknown" in warning and str(link) in warning
    assert held.exists()
    alias.unlink()  # the link dangles
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not held.exists()


@pytest.mark.windows
def test_a_link_through_another_counts_below_a_name_with_a_final_dot(home, tmp_path, now):
    """Win32 drops the dot, finds nothing, and the link would look like a dangling one."""
    root = tmp_path / "dot." / "cache"
    cache = long_path(root)
    environment = make_environment(cache, tmp_path)
    held = old_archive(cache, "a1", now)
    alias = tmp_path / "alias.py"
    alias.symlink_to(held / "data.msgpack")
    link = Path("lib", "site-packages", "foo.py")
    (environment / link).symlink_to(alias)
    exe = uv_with_version(tmp_path).path
    result = chore(home, root, now, uv_exe=exe)
    assert held.exists() and environment.exists(), result.stderr
    [warning] = warnings_of(result)
    assert "the archive references are unknown" in warning and str(link) in warning
    alias.unlink()  # the link dangles
    result = chore(home, root, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not held.exists() and environment.exists()


def test_a_group_beside_an_environment_is_still_read(home, cache, tmp_path, now):
    make_environment(cache, tmp_path)
    pointer, held = link_archive(cache, "g", "h", write=write_pointer_file)
    stamp(held, now - 30 * DAY)
    orphan = old_archive(cache, "a2", now)
    half = pointer.with_name("half")
    half.write_bytes(b"")
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    [warning] = warnings_of(result)
    assert str(half) in warning and orphan.exists()
    half.unlink()
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == []
    assert held.exists() and not orphan.exists()


@pytest.mark.posix  # mode bits: a directory that can be listed but not searched
def test_an_entry_that_may_be_an_environment_keeps_every_archive(home, cache, tmp_path, now):
    environment = make_environment(cache, tmp_path)
    orphan = old_archive(cache, "a1", now)
    with unlistable(environment, 0o600):
        result = run_twice(home, cache, tmp_path, now)
    assert result.returncode == 1 and ", 1 errors" in result.stderr, result.stderr
    assert environment.exists() and orphan.exists()


@pytest.mark.parametrize("place", ["pypi", "pypi/foo"])
@pytest.mark.parametrize("mark", ["CACHEDIR.TAG", "pyvenv.cfg"])
@pytest.mark.parametrize("bucket", ["wheels-v7", "sdists-v10"])
def test_a_mark_of_an_environment_hides_no_pointer_in_another_bucket(
    home, cache, tmp_path, now, bucket, mark, place
):
    """The cache root holds a CACHEDIR.TAG as well."""
    held = old_archive(cache, "a1", now)
    (cache / "CACHEDIR.TAG").write_text("")
    write_pointer_file(make_dir(cache / bucket / "pypi" / "foo") / "p", held)
    stray = cache / bucket / place / mark
    stray.write_text("x")
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    [warning] = warnings_of(result)
    assert "the archive references are unknown" in warning and str(stray) in warning
    assert held.exists()
    stray.unlink()
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists()


# Virtual environments in archives -----


@both
def test_an_environment_in_an_archive_goes_with_its_idle_pointer(
    home, cache, tmp_path, now, finished
):
    """Its links to itself, such as `python3 -> python`, name no user of it."""
    pointer, environment = cached_environment(cache, tmp_path, finished=finished)
    orphan = old_archive(cache, "a1", now)
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists() and environment.exists() and os.path.lexists(pointer)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0 and "in 1 units, 0 errors" in result.stderr, result.stderr
    assert not environment.exists() and not os.path.lexists(pointer)


@both
def test_an_environment_in_an_archive_without_a_pointer_goes_after_14_days(
    home, cache, tmp_path, now, finished
):
    environment = make_environment(cache, tmp_path, "env", finished=finished, bucket="archive-v0")
    exe = uv_with_version(tmp_path).path
    for night, stays in ((now + 13 * DAY, True), (now + 15 * DAY, False)):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0 and warnings_of(result) == [], result.stderr
        assert environment.exists() == stays


@both
def test_an_archive_stays_while_an_environment_in_an_archive_links_to_it(
    home, cache, tmp_path, now, finished
):
    pointer, environment = cached_environment(cache, tmp_path, finished=finished)
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    link = environment / "lib" / "site-packages" / "foo.py"
    link.symlink_to(held / "data.msgpack")
    exe = uv_with_version(tmp_path).path
    result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert not environment.exists() and not os.path.lexists(pointer)
    assert held.exists()  # the links were read before the environment went
    result = chore(home, cache, now + 4 * DAY, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not held.exists()


def test_an_archive_without_a_mark_is_not_walked(home, cache, tmp_path, now):
    """An unpacked wheel. A link in it names nothing that uv uses, and is no doubt."""
    wheel = make_dir(cache / "archive-v0" / "wheel")
    named = old_archive(cache, "a1", now)
    (wheel / "foo").symlink_to(named, target_is_directory=True)
    (wheel / "away").symlink_to(make_dir(tmp_path / "elsewhere"), target_is_directory=True)
    with unlistable(wheel, 0o300):
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert wheel.exists() and not named.exists()


def test_a_link_from_an_environment_in_an_archive_to_a_directory_outside_the_cache_keeps_no_archive(
    home, cache, tmp_path, now
):
    pointer, environment = cached_environment(cache, tmp_path)
    orphan = old_archive(cache, "a1", now)
    link = environment / "lib" / "site-packages" / "foo"
    link.symlink_to(make_dir(tmp_path / "elsewhere"), target_is_directory=True)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists() and environment.exists() and os.path.lexists(pointer)


def test_a_link_from_an_environment_in_an_archive_to_a_directory_of_the_cache_keeps_every_archive(
    home, cache, tmp_path, now
):
    """Also its own archive: without references the chore cannot tell who uses it."""
    pointer, environment = cached_environment(cache, tmp_path)
    orphan = old_archive(cache, "a1", now)
    link = environment / "lib" / "site-packages" / "foo"
    link.symlink_to(make_dir(cache / "wheels-v7"), target_is_directory=True)
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 20 * DAY):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        [warning] = warnings_of(result)
        assert "the archive references are unknown" in warning and str(link) in warning
        assert orphan.exists() and environment.exists() and os.path.lexists(pointer)
    link.unlink()
    result = chore(home, cache, now + 21 * DAY, uv_exe=exe)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert not orphan.exists()


@pytest.mark.posix  # mode bits: a directory that can be listed but not searched
def test_an_archive_that_may_be_an_environment_keeps_every_archive(home, cache, tmp_path, now):
    _, environment = cached_environment(cache, tmp_path)
    orphan = old_archive(cache, "a1", now)
    with unlistable(environment, 0o600):
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 1 and ", 1 errors" in result.stderr, result.stderr
    assert environment.exists() and orphan.exists()


# Unknown references -----


def run_twice(home, cache, tmp_path, now, later=20 * DAY):
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    return chore(home, cache, now + later, uv_exe=exe)


def test_symlinked_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    elsewhere = tmp_path / "elsewhere"
    ptr = make_dir(elsewhere / "index" / "h")
    (ptr / "p").symlink_to(f"{cache}/archive-v0/a1")
    (cache / "wheels-v7").symlink_to(elsewhere)
    run_twice(home, cache, tmp_path, now)
    assert orphan.exists()


@pytest.mark.parametrize("name", ["environments-v2.txt", "wheels-v7.txt", "sdists-v10"])
def test_a_stray_file_with_the_name_of_a_pointer_bucket_changes_nothing(
    home, cache, tmp_path, now, name
):
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    write_pointer_file(make_dir(cache / "wheels-v7" / "g") / "h", held)
    (cache / name).write_text("x")
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists() and (cache / name).exists()


def test_symlinked_directory_in_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    elsewhere = make_dir(tmp_path / "elsewhere" / "g")
    (elsewhere / "l").symlink_to(f"{cache}/archive-v0/a1")
    (cache / "environments-v2").mkdir()
    (cache / "environments-v2" / "g").symlink_to(elsewhere)
    run_twice(home, cache, tmp_path, now)
    assert orphan.exists()


def test_unreadable_directory_in_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    hidden = make_dir(cache / "wheels-v7" / "index" / "h")
    with unlistable(hidden):
        result = run_twice(home, cache, tmp_path, now)
    assert orphan.exists() and result.returncode == 1


@pytest.mark.parametrize("bucket", ["wheels-v7", "environments-v2"])
def test_unreadable_bucket_is_one_error_though_two_reads_fail(home, cache, tmp_path, now, bucket):
    """The unit listing and the reference walk both read the bucket."""
    orphan = make_dir(cache / "archive-v0" / "a1")
    make_dir(cache / bucket / "g")
    with unlistable(cache / bucket, 0o300):
        result = run_twice(home, cache, tmp_path, now)
    assert orphan.exists() and result.returncode == 1
    assert ", 1 errors" in result.stderr, result.stderr


def test_a_root_that_was_reported_earlier_still_makes_the_listing_a_doubt(
    home, tmp_path, uvchore, now
):
    cache = make_dir(tmp_path / "cache" / "archive-v0" / "a1").parent.parent
    errors = Errors()
    ctx = SimpleNamespace(now=now, errors=errors, fail=errors.add)
    with unlistable(cache, 0o300):
        children(cache, errors=errors)  # an earlier read of the root reported it
        c = uvchore.Cache(ctx, cache)
        c.scan_root()
    assert c.references() is None
    assert len(errors) == 1


def test_unreadable_directory_in_environments_bucket_means_references_unknown(
    home, cache, tmp_path, now
):
    orphan = make_dir(cache / "archive-v0" / "a1")
    hidden = make_dir(cache / "environments-v2" / "g")
    with unlistable(hidden):
        result = run_twice(home, cache, tmp_path, now)
    assert orphan.exists() and result.returncode == 1


@pytest.mark.posix  # mode bits: a directory that can be listed but not searched
def test_each_unreadable_environment_is_an_error_also_beside_another_doubt(
    home, cache, tmp_path, now
):
    orphan = make_dir(cache / "archive-v0" / "a1")
    (cache / "wheels-v7").symlink_to(make_dir(tmp_path / "elsewhere"))
    first, second = (make_dir(cache / "environments-v2" / name) for name in ("x", "y"))
    with unlistable(first, 0o600), unlistable(second, 0o600):
        result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert orphan.exists() and result.returncode == 1
    errors = [line for line in result.stderr.splitlines() if "ERROR" in line]
    assert all(any(str(path) in line for line in errors) for path in (first, second)), errors


class LstatFails:
    """A scandir entry whose lstat fails, as on a file system that reports EIO."""

    def __init__(self, entry):
        self._entry = entry
        self.name = entry.name
        self.path = entry.path

    def stat(self, *, follow_symlinks=True):
        raise OSError(errno.EIO, "Input/output error", self.path)

    def __getattr__(self, name):
        return getattr(self._entry, name)


def fail_lstat_of(monkeypatch, directory, name):
    real = platform.scandir

    @contextmanager
    def scandir(top):
        with real(top) as scan:
            yield (LstatFails(e) if Path(e.path) == directory / name else e for e in scan)

    monkeypatch.setattr(platform, "scandir", scandir)


@pytest.mark.parametrize("bucket", ["environments-v2", "wheels-v7", "sdists-v10"])
def test_referencing_bucket_that_cannot_be_looked_at_means_references_unknown(
    home, tmp_path, monkeypatch, uvchore, now, bucket, capsys
):
    cache = tmp_path / "cache"
    make_dir(cache / "archive-v0" / "a1")
    make_dir(cache / bucket / "g")
    fail_lstat_of(monkeypatch, cache, bucket)
    errors = Errors(announce=True)
    ctx = SimpleNamespace(now=now, errors=errors, fail=errors.add)
    c = uvchore.Cache(ctx, cache)
    c.scan_root()
    assert c.references() is None
    assert len(errors) == 1 and bucket in errors[0]
    assert capsys.readouterr().err.count("the archive references are unknown") == 1


in_each_bucket = pytest.mark.parametrize("bucket", ["environments-v2", "wheels-v7", "sdists-v10"])


@in_each_bucket
@pytest.mark.parametrize("name", ["x", "pyvenv.cfg"])
def test_a_stray_file_directly_in_a_pointer_bucket_changes_nothing(
    home, cache, tmp_path, now, bucket, name
):
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    write_pointer_file(make_dir(cache / bucket / "g") / "h", held)
    stray = cache / bucket / name
    stray.write_text("x")
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists() and stray.exists()


@in_each_bucket
def test_a_pointer_file_directly_in_a_pointer_bucket_keeps_its_archive(
    home, cache, tmp_path, now, bucket
):
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    write_pointer_file(make_dir(cache / bucket) / "p", held)
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists()


@pytest.mark.parametrize("mark", ["pyvenv.cfg", "CACHEDIR.TAG"])
def test_a_stray_mark_beside_pointer_files_hides_none(home, cache, tmp_path, now, mark):
    """It makes the group look like an environment, in which no other file is a pointer."""
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    group = make_dir(cache / "environments-v2" / "g")
    write_pointer_file(group / "h", held)
    (group / mark).write_text("x")
    (group / "notes").write_text("no pointer")
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists()


@in_each_bucket
def test_a_stray_link_directly_in_a_pointer_bucket_keeps_the_archives_until_somebody_removes_it(
    home, cache, tmp_path, now, bucket
):
    orphan = old_archive(cache, "a1", now)
    path = make_dir(cache / bucket) / "x"
    path.symlink_to(tmp_path / "missing")
    exe = uv_with_version(tmp_path).path
    for night in (now, now + 20 * DAY):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        assert any("references are unknown" in w and str(path) in w for w in warnings_of(result))
        assert os.path.lexists(path) and orphan.exists()
    path.unlink()
    result = chore(home, cache, now + 21 * DAY, uv_exe=exe)
    assert result.returncode == 0 and not orphan.exists()


@pytest.mark.parametrize("known", [False, True])
def test_a_pointer_that_cannot_be_read_is_logged_also_when_the_references_are_unknown(
    home, cache, tmp_path, monkeypatch, uvchore, now, capsys, known
):
    """Without references the failure is no new error: `references` reported why it has none."""
    pointer, _ = link_archive(cache, "g", "h")
    errors = Errors()
    c = uvchore.Cache(SimpleNamespace(now=now, errors=errors, fail=errors.add), cache)
    c.scan_root()

    def fail(path):
        raise OSError(errno.EIO, "boom", str(path))

    monkeypatch.setattr(platform, "readlink", fail)
    capsys.readouterr()
    c.environment_units({} if known else None, False)
    err = capsys.readouterr().err
    assert len(errors) == known
    if not known:
        assert err.startswith("DEBUG:") and str(pointer) in err and "boom" in err


def test_unknown_references_build_no_env_link_units(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    (cache / "sdists-v10").symlink_to(tmp_path / "missing")
    run_twice(home, cache, tmp_path, now)
    assert os.path.lexists(link) and archive.exists()


@pytest.mark.posix  # realpath on Windows gives the spelling on disk
def test_symlink_to_an_archive_name_that_is_not_on_disk_exactly_is_a_doubt(
    home, cache, tmp_path, monkeypatch, uvchore, now
):
    """A file system can find `A1` for the archive `a1`. The chore must not call `a1` an orphan."""
    make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    (pointer / "p").symlink_to("../../../archive-v0/A1")
    monkeypatch.setattr(
        references, "canonical", os.path.realpath
    )  # the volume spells `A1` as given
    errors = Errors()
    ctx = SimpleNamespace(now=now, errors=errors, fail=errors.add)
    c = uvchore.Cache(ctx, cache)
    c.scan_root()
    answer_lookups(monkeypatch, "A1", exists=False)
    assert c.references() is not None  # a dangling pointer is no doubt
    answer_lookups(monkeypatch, "A1", exists=True)
    assert c.references() is None


# Path resolution -----


def test_root_through_dotdot_and_symlink_resolves_references(home, tmp_path, now):
    real = tmp_path / "real" / "cache"
    (tmp_path / "other").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    root = tmp_path / "other" / ".." / "alias" / "cache"
    orphan = make_dir(real / "archive-v0" / "a1")
    stamp(orphan, now - 30 * DAY)
    absolute = make_dir(real / "archive-v0" / "a2")
    stamp(absolute, now - 30 * DAY)
    pointer = make_dir(real / "wheels-v7" / "index" / "h")
    (pointer / "rel").symlink_to("../../../archive-v0/a1")
    (pointer / "abs").symlink_to(tmp_path / "alias" / "cache" / "archive-v0" / "a2")
    stale = make_dir(real / "archive-v0" / "a3")
    stamp(stale, now - 30 * DAY)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 20 * DAY):
        result = chore(home, root, at, uv_exe=exe)
        assert result.returncode == 0
        assert not pointer.exists() or at == now
    assert orphan.exists() and absolute.exists()  # the pointer went only on the last run
    assert not stale.exists() and "references are unknown" not in result.stderr


def test_symlinked_root_is_followed_and_references_match(home, tmp_path, now):
    """A link can name its archive relative, through the symlinked root, or by the real path."""
    real = tmp_path / "real"
    root = tmp_path / "cache"
    held = {name: make_dir(real / "archive-v0" / name) for name in ("a1", "a2", "a3")}
    orphan = make_dir(real / "archive-v0" / "a4")
    for path in (*held.values(), orphan):
        stamp(path, now - 30 * DAY)
    pointer = make_dir(real / "wheels-v7" / "index" / "h")
    (pointer / "rel").symlink_to("../../../archive-v0/a1")
    (pointer / "alias").symlink_to(root / "archive-v0" / "a2")
    (pointer / "real").symlink_to(real / "archive-v0" / "a3")
    build = make_dir(real / "builds-v0" / "x")
    skipped = make_dir(tmp_path / "elsewhere" / "a" / "b")
    (real / "git-v0").symlink_to(tmp_path / "elsewhere")
    root.symlink_to(real)
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 20 * DAY):
        result = chore(home, root, at, uv_exe=exe)
        assert result.returncode == 0, result.stderr
    assert not build.exists() and not pointer.exists()
    assert all(path.exists() for path in held.values()) and not orphan.exists()
    assert skipped.exists()
    assert "references are unknown" not in result.stderr
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count(f"{real / 'git-v0'} is a symlink, so the chore skips it") == 1
    assert str(real / "builds-v0" / "x") in state_units(home)


def test_reported_symlinked_root_is_followed(home, tmp_path, now):
    real = tmp_path / "real"
    root = tmp_path / "cache"
    unit = make_dir(real / "builds-v0" / "x")
    root.symlink_to(real)
    exe = naming_tool(tmp_path / "bin" / "uv", "uv", root).path
    for at in (now, now + 3 * DAY):
        env = chore_env(home, at)
        result = run_chore("uv", home, {"chores": {"uv": {"executable": str(exe)}}}, env)
        assert result.returncode == 0, result.stderr
    assert not unit.exists()
    assert f"{root} resolves to {real}" in result.stderr


def test_symlinked_root_to_a_regular_file_is_an_error(home, tmp_path, now):
    target = tmp_path / "cache-file"
    target.write_text("x")
    root = tmp_path / "cache"
    root.symlink_to(target)
    result = chore(home, root, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 1 and target.read_text() == "x"
    assert f"{target} is not a directory" in result.stderr


@pytest.mark.macos
def test_root_spelled_in_another_case_resolves_references(home, tmp_path, now):
    """uv writes links in the on-disk case. The config `root` may spell the cache differently."""
    real = tmp_path / "CaseCache"
    spelled = tmp_path / "casecache"
    held = make_dir(real / "archive-v0" / "a1")
    stale = make_dir(real / "archive-v0" / "a2")
    stamp(held, now - 30 * DAY)
    stamp(stale, now - 30 * DAY)
    pointer = make_dir(real / "wheels-v7" / "index" / "h")
    (pointer / "abs").symlink_to(real / "archive-v0" / "a1")
    assert spelled.exists(), "the test volume must ignore case"
    exe = uv_with_version(tmp_path).path
    for at in (now, now + 20 * DAY):
        result = chore(home, spelled, at, uv_exe=exe)
        assert result.returncode == 0, result.stderr
    assert held.exists() and not stale.exists()
    assert "references are unknown" not in result.stderr


# Evidence of shared archives -----


@pytest.mark.parametrize("write", [write_link, write_pointer_file])
def test_env_link_with_recently_read_shared_archive_kept(home, cache, tmp_path, now, write):
    link, archive = link_archive(cache, "g", "l", "a1", write=write)
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    write(pointer / "p", archive)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert os.path.lexists(link) and pointer.exists() and archive.exists()
    assert chore(home, cache, now + 6 * DAY, uv_exe=exe).returncode == 0
    assert not os.path.lexists(link) and not pointer.exists()


def test_env_link_and_build_lock_take_the_evidence_of_the_link(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    lock = build_lock(link)
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    write_pointer(pointer / "p", archive)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert os.path.lexists(link) and lock.exists()
    stamp(lock, now + 5 * DAY)  # uv opens the lock only to build: it is no use of the environment
    result = chore(home, cache, now + 6 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and archive.exists()


def test_env_group_and_build_lock_take_the_evidence_of_link_and_archive(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    lock = build_lock(link)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp(lock, now + 2 * DAY)  # uv opens the lock only to build: it is no use of the environment
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and not archive.exists()


@pytest.mark.parametrize("write", [write_link, write_pointer_file])
def test_pointer_kept_only_by_recent_archive_read(home, cache, tmp_path, now, write):
    archive = make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    write(pointer / "p", archive)
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert pointer.exists()


@pytest.mark.parametrize("write", [write_link, write_pointer_file])
@pytest.mark.parametrize(
    "unit, below",
    [
        ("wheels-v7/pypi/src", ""),
        ("wheels-v7/index/h", "src"),
        ("wheels-v7/git/h", "sha/src"),
        ("sdists-v9/pypi/src", "1.0/rev"),
        ("sdists-v9/index/h", "src/1.0/rev"),
    ],
)
def test_a_pointer_of_a_package_with_the_name_src_keeps_its_archive(
    home, cache, tmp_path, now, write, unit, below
):
    """The archive is old, and a read of it is a use of the unit."""
    archive = make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / unit / below) / "p"
    write(pointer, archive)
    exe = uv_with_version(tmp_path).path
    stamp(archive, now - 30 * DAY)
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    assert archive.exists()
    stamp(archive / "data.msgpack", now + 2 * DAY)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert os.path.lexists(pointer) and archive.exists()


def test_a_symlink_in_an_unpacked_source_distribution_stops_no_cleaning(home, cache, tmp_path, now):
    held, orphan = old_archive(cache, "a1", now), old_archive(cache, "a2", now)
    revision = make_dir(cache / "sdists-v10" / "pypi" / "foo" / "1.0" / "rev")
    write_pointer(revision / "foo-1.0-py3-none-any", held)
    (make_dir(revision / "src" / "docs") / "readme").symlink_to("../README.md")
    result = chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path)
    assert result.returncode == 0 and warnings_of(result) == [], result.stderr
    assert held.exists() and not orphan.exists()


def test_link_outside_the_archives_does_not_hide_the_archive_evidence(home, cache, tmp_path, now):
    archive = make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    write_pointer(pointer / "p", archive)
    (pointer / "q").symlink_to(tmp_path / "elsewhere")
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert pointer.exists()


def test_shared_archive_is_looked_at_once(home, tmp_path, monkeypatch, uvchore, now):
    cache = tmp_path / "cache"
    archive = make_dir(cache / "archive-v0" / "a1")
    for name in ("h1", "h2"):
        pointer = make_dir(cache / "wheels-v7" / "index" / name)
        write_pointer(pointer / "p", archive)
    looked = []
    real = uvchore.look
    monkeypatch.setattr(uvchore, "look", lambda p, **kw: looked.append(p) or real(p, **kw))
    ctx = SimpleNamespace(now=now, errors=Errors())
    c = uvchore.Cache(ctx, cache)
    c.scan_root()
    evidence = c.linked_evidence()
    for unit in c.deep(("wheels-v*",)):
        evidence(unit)
    assert looked.count(archive) == 1


# Removing an empty group directory -----


@pytest.fixture
def empty_group(cache):
    """An environment group directory that no run of the chore emptied."""
    group = cache / "environments-v2" / "g"
    group.mkdir(parents=True)
    return group


def test_an_empty_group_dir_goes_once_it_is_idle(home, cache, tmp_path, now, empty_group):
    exe = uv_with_version(tmp_path).path
    for night, stays in ((now, True), (now + DAY, True), (now + 3 * DAY, False)):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        assert empty_group.exists() is stays


def test_a_dry_run_only_names_an_idle_empty_group_dir(home, cache, tmp_path, now, empty_group):
    exe = uv_with_version(tmp_path).path
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    dry = {"HOUSEKEEPING_DRY_RUN": "1"}
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe, env=dry)
    assert result.returncode == 0, result.stderr
    assert f"would delete {empty_group}" in result.stderr
    assert empty_group.exists()


@pytest.mark.windows
@pytest.mark.parametrize("name", ["missing letter", "share", "missing share"])
@pytest.mark.parametrize("place", ["wheels-v7/index/h", "environments-v2/tool-1a2b"])
def test_a_link_by_a_name_that_says_little_keeps_every_archive(
    cache, now, uvchore, monkeypatch, capsys, name, place
):
    monkeypatch.setattr(uvchore, "symlink_link_mode", lambda: False)  # else every archive stays
    held = make_dir(cache / "archive-v0" / "a1")
    stamp(held, now - 30 * DAY)
    unit = make_dir(cache / place)
    if place.startswith("environments"):
        (unit / "CACHEDIR.TAG").write_text("")
    link = unit / "p"
    link.symlink_to(names_that_say_little(held)[name], target_is_directory=True)
    ctx = clean_with(uvchore, monkeypatch, cache, now, frozenset)
    assert held.exists() and ctx.errors == []
    [warning] = [line for line in capsys.readouterr().err.splitlines() if "WARNING" in line]
    assert "the archive references are unknown" in warning and str(link) in warning
    link.unlink()  # without it, the archive goes
    clean_with(uvchore, monkeypatch, cache, now, frozenset)
    assert not held.exists()


def clean_with(uvchore, monkeypatch, cache, at, used_paths):
    """Clean the cache in this process, with the given in-use check. Return the context."""
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(at))
    monkeypatch.setattr("housekeeping.reap.used_paths", used_paths)
    ctx = Context.start("uv")
    try:
        uvchore.clean(ctx, cache)
    finally:
        ctx.close()
    return ctx


def test_an_unknown_in_use_check_keeps_an_idle_empty_group_dir(
    home, cache, tmp_path, now, empty_group, uvchore, monkeypatch
):
    assert chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path).returncode == 0

    def unknown():
        raise InUseUnknown("lsof failed")

    ctx = clean_with(uvchore, monkeypatch, cache, now + 3 * DAY, unknown)
    assert empty_group.exists()
    assert len(ctx.errors) == 1 and "nothing is deleted" in ctx.errors[0]


@pytest.mark.windows
def test_an_empty_group_dir_that_a_process_holds_is_kept_as_in_use(
    home, cache, tmp_path, now, empty_group, uvchore, monkeypatch, capsys
):
    assert chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path).returncode == 0
    with platform.open_dir(empty_group, grantable=False):
        ctx = clean_with(uvchore, monkeypatch, cache, now + 3 * DAY, frozenset)
    assert empty_group.exists() and ctx.errors == [] and ctx.deleted == 0
    assert f"kept {empty_group}: in use" in capsys.readouterr().err
    clean_with(uvchore, monkeypatch, cache, now + 6 * DAY, frozenset)
    assert not empty_group.exists()


@pytest.mark.parametrize("change", ["filled", "removed"])
def test_an_empty_group_dir_that_changes_before_its_delete_is_no_error(
    home, cache, tmp_path, now, empty_group, uvchore, monkeypatch, change
):
    """The change comes with the second in-use check, after the chore decided to delete."""
    assert chore(home, cache, now, uv_exe=uv_with_version(tmp_path).path).returncode == 0
    checks = []

    def used_paths():
        checks.append(None)
        if len(checks) == 2:
            (empty_group / "new").touch() if change == "filled" else empty_group.rmdir()
        return frozenset()

    ctx = clean_with(uvchore, monkeypatch, cache, now + 3 * DAY, used_paths)
    assert len(checks) == 2
    assert ctx.errors == [] and ctx.deleted == 0
    assert (empty_group / "new").exists() is (change == "filled")


@pytest.mark.posix  # refuses an rmdir by mode bits; `unwritable` on Windows refuses only new entries
def test_failure_to_remove_emptied_group_dir_is_reported(home, cache, tmp_path, now):
    link, _ = link_archive(cache, "g", "l", "a1")
    exe = uv_with_version(tmp_path).path
    chore(home, cache, now, uv_exe=exe)
    bucket = cache / "environments-v2"
    bucket.chmod(0o555)
    try:
        result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    finally:
        bucket.chmod(0o755)
    assert result.returncode == 1 and "environments-v2/g" in result.stderr
    assert not os.path.lexists(link)


@pytest.mark.parametrize(
    "version", ["uv 0.12.23", "uv 0.12.23 (abc 2026-01-01 x86_64-unknown-linux-gnu)"]
)
def test_min_uv_version_accepted(home, cache, tmp_path, now, version):
    unit = make_dir(cache / "builds-v0" / "x")
    exe = uv_with_version(tmp_path, version).path
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert not unit.exists()


@pytest.mark.posix  # XDG_CONFIG_DIRS
@pytest.mark.parametrize(
    "value", ["/nonexistent-a::/nonexistent-b", ":/nonexistent-a", "/nonexistent-a:", ":", ""]
)
def test_empty_xdg_config_dirs_entry_is_skipped(home, monkeypatch, uvchore, capsys, value):
    monkeypatch.setenv("XDG_CONFIG_DIRS", value)
    assert uvchore.symlink_link_mode() is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "text",
    ['pip = {\n  link-mode = "symlink",\n}\n', 'pip = { link-mode = "symlink", }\n'],
    ids=["multiline", "trailing-comma"],
)
def test_toml_11_pip_table_means_symlink_mode(home, uvchore, text):
    write_toml(user_toml(home), text)
    assert uvchore.symlink_link_mode() is True  # by parse or by fail safe, on any Python


BOGUS = "link-mode = = ="


def test_explicit_config_file_is_the_only_file(home, tmp_path, monkeypatch, uvchore):
    write_toml(user_toml(home), BOGUS)
    write_toml(tmp_path / "dirs" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "dirs"))
    write_toml(tmp_path / "x.toml", 'link-mode = "copy"\n')
    monkeypatch.setenv("UV_CONFIG_FILE", str(tmp_path / "x.toml"))
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix  # XDG_CONFIG_DIRS
def test_first_existing_xdg_dirs_file_wins(home, tmp_path, monkeypatch, uvchore):
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", 'link-mode = "copy"\n')
    write_toml(tmp_path / "d2" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setenv("XDG_CONFIG_DIRS", f"{tmp_path / 'd1'}:{tmp_path / 'd2'}")
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix  # XDG_CONFIG_DIRS and /etc
def test_xdg_dirs_file_hides_etc_uv(home, tmp_path, monkeypatch, uvchore):
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", 'link-mode = "copy"\n')
    write_toml(tmp_path / "etc" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setattr(uvchore, "SYSTEM_CONFIG_DIR", tmp_path / "etc")
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "d1"))
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix  # XDG_CONFIG_DIRS
def test_relative_entry_after_an_existing_file_is_not_reached(
    home, tmp_path, monkeypatch, uvchore, capsys
):
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", 'link-mode = "copy"\n')
    monkeypatch.setenv("XDG_CONFIG_DIRS", f"{tmp_path / 'd1'}:rel")
    assert uvchore.symlink_link_mode() is False
    assert capsys.readouterr().err == ""


# Files that are not regular -----

PROBE = """\
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("uv_chore", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.SYSTEM_CONFIG_DIR = Path(sys.argv[2])
module.DEFAULT_XDG_CONFIG_DIRS = sys.argv[3]
{prelude}
print(module.symlink_link_mode())
"""


def link_mode_in_child(tmp_path, prelude=""):
    """symlink_link_mode() in a child process, so that a blocked read fails the test, not hangs it."""
    args = [str(CHORES / "uv.py"), str(tmp_path / "no-etc"), str(tmp_path / "no-etc-xdg")]
    return subprocess.run(
        [sys.executable, "-c", PROBE.format(prelude=prelude), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,  # failure bound: a read of a FIFO blocks forever
    )


def not_regular(path, kind):
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "dangling":
        path.symlink_to(path.parent / "missing")
    elif kind == "devnull":
        path.symlink_to(os.devnull)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    else:  # "unsearchable": a regular file below a directory that no one may search
        path.write_text(BOGUS)
        path.parent.chmod(0)


@pytest.mark.posix  # XDG_CONFIG_DIRS, FIFO, /dev/null
@pytest.mark.parametrize("kind", ["dangling", "devnull", "directory", "fifo", "unsearchable"])
def test_system_file_that_is_not_regular_is_skipped(home, tmp_path, monkeypatch, kind):
    first = tmp_path / "d1" / "uv" / "uv.toml"
    write_toml(tmp_path / "d2" / "uv" / "uv.toml", SYMLINK)
    monkeypatch.setenv("XDG_CONFIG_DIRS", f"{tmp_path / 'd1'}:{tmp_path / 'd2'}")
    not_regular(first, kind)
    try:
        result = link_mode_in_child(tmp_path)
    finally:
        first.parent.chmod(0o755)
    assert result.stdout == "True\n" and result.stderr == ""


@pytest.mark.posix  # /etc, FIFO, /dev/null
@pytest.mark.parametrize("kind", ["dangling", "devnull", "directory", "fifo"])
def test_etc_uv_file_that_is_not_regular_is_skipped(home, tmp_path, monkeypatch, kind):
    not_regular(tmp_path / "no-etc" / "uv" / "uv.toml", kind)
    result = link_mode_in_child(tmp_path)
    assert result.stdout == "False\n" and result.stderr == ""


@pytest.mark.posix  # FIFO, /dev/null
@pytest.mark.parametrize("variable", ["user", "UV_CONFIG_FILE"])
@pytest.mark.parametrize("kind", ["fifo", "devnull"])
def test_config_file_that_is_a_device_or_fifo_means_symlink_mode(
    home, tmp_path, monkeypatch, variable, kind
):
    path = user_toml(home)
    if variable == "UV_CONFIG_FILE":
        path = tmp_path / "explicit.toml"
        monkeypatch.setenv("UV_CONFIG_FILE", str(path))
    not_regular(path, kind)
    result = link_mode_in_child(tmp_path)
    assert result.stdout == "True\n"
    assert result.stderr.count("WARNING") == 1 and str(path) in result.stderr


@pytest.mark.posix  # FIFO
def test_fifo_swapped_in_after_the_check_is_not_read(home, tmp_path):
    fifo = user_toml(home)
    not_regular(fifo, "fifo")
    prelude = (
        f"real = os.stat\nos.stat = lambda p, *a, **k: real(sys.argv[1]) if str(p) == {str(fifo)!r}"
        " else real(p, *a, **k)"
    )
    result = link_mode_in_child(tmp_path, prelude)
    assert result.stdout == "True\n" and result.stderr.count("WARNING") == 1


@pytest.mark.posix  # XDG_CONFIG_DIRS, mode bits
@pytest.mark.parametrize("system, expected", [(SYMLINK, True), ('link-mode = "copy"\n', False)])
@pytest.mark.parametrize("kind", ["dangling", "unreadable"])
def test_user_file_that_uv_treats_as_absent_is_skipped(
    home, tmp_path, monkeypatch, uvchore, capsys, kind, system, expected
):
    user = user_toml(home)
    if kind == "dangling":
        not_regular(user, kind)
    else:
        write_toml(user, BOGUS)
        user.chmod(0)
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", system)
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "d1"))
    try:
        assert uvchore.symlink_link_mode() is expected
    finally:
        if kind == "unreadable":
            user.chmod(0o644)
    assert capsys.readouterr().err == ""


# The user's UV_CACHE_DIR reaches the chore as HOUSEKEEPING_USER_UV_CACHE_DIR -----


def _run_default_root(home, tmp_path, now, env, reported):
    """Two nights with a uv that reports `reported`. Return the environment of each `cache dir`."""
    fake = naming_tool(tmp_path / "bin" / "uv", "uv", reported)
    for at in (now, now + 3 * DAY):
        result = run_chore(
            "uv", home, {"chores": {"uv": {"executable": str(fake.path)}}}, chore_env(home, at, env)
        )
        assert result.returncode == 0, result.stderr
    return [call.env for call in fake.calls if call.args == ("cache", "dir")]


def test_default_root_is_the_user_uv_cache_dir(home, tmp_path, now):
    user, private = tmp_path / "user", tmp_path / "private"
    user_unit = make_dir(user / "builds-v0" / "x")
    private_unit = make_dir(private / "builds-v0" / "y")
    env = {"UV_CACHE_DIR": str(private), "HOUSEKEEPING_USER_UV_CACHE_DIR": str(user)}
    told = _run_default_root(home, tmp_path, now, env, reported=user)
    assert [env.get("UV_CACHE_DIR") for env in told] == [str(user)] * 2
    assert not user_unit.exists()
    assert private_unit.exists()


def test_default_root_without_a_user_uv_cache_dir_is_the_uv_default(home, tmp_path, now):
    private = tmp_path / "private"
    private_unit = make_dir(private / "builds-v0" / "y")
    default_unit = make_dir(tmp_path / "default" / "builds-v0" / "z")
    env = {"UV_CACHE_DIR": str(private)}
    told = _run_default_root(home, tmp_path, now, env, reported=tmp_path / "default")
    assert ["UV_CACHE_DIR" in env for env in told] == [False, False]
    assert not default_unit.exists()
    assert private_unit.exists()


def test_config_root_wins_over_the_user_uv_cache_dir(home, tmp_path, now):
    user, root = tmp_path / "user", tmp_path / "root"
    user_unit = make_dir(user / "builds-v0" / "x")
    root_unit = make_dir(root / "builds-v0" / "y")
    fake = uv_with_version(tmp_path)
    env = {"HOUSEKEEPING_USER_UV_CACHE_DIR": str(user)}
    for at in (now, now + 3 * DAY):
        result = chore(home, root, at, uv_exe=fake.path, env=env)
        assert result.returncode == 0, result.stderr
    assert [call.args for call in fake.calls] == [("--version",)] * 2
    assert not root_unit.exists() and user_unit.exists()


@pytest.mark.windows
def test_an_emptied_directory_that_a_process_holds_is_kept_as_in_use(empty_group, uvchore, capsys):
    errors = Errors()
    ctx = SimpleNamespace(errors=errors, fail=errors.add)
    with platform.open_dir(empty_group, grantable=False):
        uvchore.remove_empty(ctx, {empty_group})
    assert empty_group.exists() and errors == []
    assert f"kept {empty_group}: in use" in capsys.readouterr().err


@pytest.mark.posix  # refuses an rmdir by mode bits; `unwritable` on Windows refuses only new entries
def test_an_empty_directory_that_cannot_go_is_counted_once_per_path(tmp_path, uvchore, capsys):
    group = tmp_path / "group"
    empty = group / "empty"
    empty.mkdir(parents=True)
    errors = Errors(announce=True)
    ctx = SimpleNamespace(errors=errors, fail=errors.add)
    ctx.fail("an earlier read failed", empty)
    group.chmod(0o500)
    try:
        uvchore.remove_empty(ctx, {empty})
    finally:
        group.chmod(0o700)
    assert errors == ["an earlier read failed"]
    assert "Permission denied" in capsys.readouterr().err
