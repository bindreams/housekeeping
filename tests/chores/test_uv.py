import errno
import importlib.util
import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    CHORES,
    answer_lookups,
    hold_lock,
    names_that_say_little,
    run_chore,
    simulate_now,
    stamp,
)
from uvfixtures import make_git_package, make_sdist, make_wheel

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


def fake_uv(tmp_path, version="uv 0.13.1 (abc123 2026-10-14 aarch64-apple-darwin)", code=0):
    script = tmp_path / "bin" / "uv"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$1" = "--version" ]; then echo '{version}'; fi
        exit {code}
        """)
    )
    script.chmod(0o755)
    return script


def chore_env(home, at, env=None):
    """A blank system uv.toml hides the real /etc/xdg and /etc/uv from uv and the chore."""
    system = home.parent / "system-config"
    write_toml(system / "uv" / "uv.toml", "")
    return {"XDG_CONFIG_DIRS": str(system), **simulate_now(at), **(env or {})}


def chore(home, cache, at, *, uv_exe=None, env=None, **keys):
    section = {"root": str(cache), **keys}
    if uv_exe is not None:
        section["executable"] = str(uv_exe)
    return run_chore("uv", home, {"chores": {"uv": section}}, chore_env(home, at, env))


# Fake cache trees -----


def link_archive(cache, group, link, archive_id="a1", version=0):
    """environments-v2/<group>/<link> -> archive-v<version>/<id>. Return (link, archive)."""
    archive = cache / f"archive-v{version}" / archive_id
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "pyvenv.cfg").write_text("home = x\n")
    directory = cache / "environments-v2" / group
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / link
    path.symlink_to(f"../../archive-v{version}/{archive_id}")
    return path, archive


def make_dir(path, name="data"):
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


def make_env(cache, find_links, cwd, *packages):
    withs = [part for package in packages for part in ("--with", package)]
    args = ["run", "--no-project", "--python", sys.executable, "--no-index"]
    uv(cache, *args, "--find-links", str(find_links), *withs, "python", "-c", "pass", cwd=cwd)


def make_venv(cache, find_links, venv, *packages, cwd):
    uv(cache, "venv", "--python", sys.executable, str(venv), cwd=cwd)
    python = str(venv / "bin" / "python")
    args = ["pip", "install", "--python", python, "--no-index", "--find-links", str(find_links)]
    uv(cache, *args, *packages, cwd=cwd)


def imports(venv, module):
    command = [str(venv / "bin" / "python"), "-c", f"import {module}; print({module}.VALUE)"]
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
@pytest.mark.posix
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
@pytest.mark.posix
def test_cached_environment_used_today_kept(home, cache, work, find_links, now):
    make_env(cache, find_links, work, "foo")
    assert chore(home, cache, now).returncode == 0
    (group,) = bucket(cache, "environments").iterdir()
    (link,) = [path for path in group.iterdir() if path.is_symlink()]
    archive = bucket(cache, "archive") / os.readlink(link).rsplit("/", 1)[1]
    stamp_tree(archive, now + 15 * DAY - 3600)
    stamp(link, now + 15 * DAY - 3600)
    assert chore(home, cache, now + 15 * DAY).returncode == 0
    assert link.is_symlink() and archive.is_dir()
    make_env(cache, find_links, work, "foo")


@pytest.mark.uv
@pytest.mark.posix
def test_archive_behind_fresh_wheel_pointer_kept(home, cache, work, find_links, now):
    make_venv(cache, find_links, work / "v", "foo", cwd=work)
    assert chore(home, cache, now).returncode == 0
    wheels = bucket(cache, "wheels")
    pointers = [p for p in wheels.rglob("*") if p.is_symlink()]
    assert len(pointers) == 1
    pointer = pointers[0]
    archive = bucket(cache, "archive") / os.readlink(pointer).rsplit("/", 1)[1]
    for parent in pointer.parents:
        if parent == wheels:
            break
        stamp(parent, now + 14 * DAY)
    stamp(pointer, now + 14 * DAY)
    result = chore(home, cache, now + 15 * DAY)
    assert result.returncode == 0, result.stderr
    assert pointer.is_symlink() and archive.is_dir()
    make_venv(cache, find_links, work / "v2", "foo", cwd=work)
    assert imports(work / "v2", "foo") == "1"


@pytest.mark.uv
@pytest.mark.posix
def test_git_and_sdist_caches_reaped_and_uv_recovers(home, cache, work, find_links, now):
    requirement = make_git_package(work / "git", "baz")
    uv(cache, "venv", "--python", sys.executable, str(work / "v"), cwd=work)
    python = str(work / "v" / "bin" / "python")
    args = ["pip", "install", "--python", python, "--no-index", "--find-links", str(find_links)]
    uv(cache, *args, "bar", requirement, cwd=work)
    git_cache = bucket(cache, "git")
    assert names(git_cache / "checkouts") and names(git_cache / "db")
    assert chore(home, cache, now).returncode == 0
    result = chore(home, cache, now + 15 * DAY)
    assert result.returncode == 0, result.stderr
    assert names(git_cache / "checkouts") == [] and names(git_cache / "db") == []
    assert list(bucket(cache, "sdists").glob("*/*")) == []
    make_venv(cache, find_links, work / "new", "bar", cwd=work)
    assert imports(work / "new", "bar") == "1"


@pytest.mark.uv
@pytest.mark.posix
def test_default_root_ignores_private_uv_cache_dir(home, tmp_path, now):
    default = Path(
        subprocess.run(
            ["uv", "--no-config", "cache", "dir"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    private = tmp_path / "private"
    stale = make_dir(default / "builds-v0" / "x")
    other = make_dir(private / "builds-v0" / "y")
    env = {"UV_CACHE_DIR": str(private)}
    for at in (now, now + 3 * DAY):
        result = run_chore("uv", home, None, chore_env(home, at, env))
        assert result.returncode == 0, result.stderr
    assert not stale.exists() and other.exists()


# Fake trees: no uv needed -----


@pytest.mark.posix
def test_unknown_entry_logged(home, cache, tmp_path, now):
    (cache / "mystery").mkdir(parents=True)
    result = chore(home, cache, now, uv_exe=fake_uv(tmp_path))
    assert result.returncode == 0
    assert "unknown uv cache entry mystery" in result.stderr
    assert (cache / "mystery").exists()


@pytest.mark.posix
def test_busy_lock_skips(home, cache, tmp_path, now):
    unit = make_dir(cache / "builds-v0" / "x")
    stamp_tree(unit, now - 5 * DAY)
    state = config.state_dir() / "uv.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"version": 1, "units": {str(unit): now - 5 * DAY}, "extras": {}}))
    exe = fake_uv(tmp_path)
    (cache / ".lock").write_text("")
    with hold_lock(cache / ".lock"):
        result = chore(home, cache, now, uv_exe=exe)
    assert result.returncode == 0
    assert "kept: uv is in use" in result.stderr
    assert unit.exists() and state_units(home) == {str(unit): now - 5 * DAY}
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0 and not unit.exists()  # the idle history survived the busy night


@pytest.mark.posix
def test_env_group_deleted_together(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    assert link.is_symlink() and archive.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.is_symlink() and not archive.exists()


@pytest.mark.posix
def test_emptied_env_group_dir_removed(home, cache, tmp_path, now):
    stale, stale_archive = link_archive(cache, "g1", "l", "a1")
    fresh, fresh_archive = link_archive(cache, "g2", "l", "a2")
    exe = fake_uv(tmp_path)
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


@pytest.mark.posix
def test_env_group_with_its_build_lock_is_removed(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l")
    build_lock(link)
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and not archive.exists()


@pytest.mark.posix
def test_build_lock_is_paired_with_its_link_by_name(home, cache, tmp_path, now):
    stale, _ = link_archive(cache, "g", "a", "a1")
    fresh, fresh_archive = link_archive(cache, "g", "a-b", "a2")  # lists between `a` and `a.lock`
    build_lock(stale)
    build_lock(fresh)
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(fresh_archive, now + 3 * DAY)
    stamp(fresh, now + 3 * DAY)
    result = chore(home, cache, now + 3 * DAY + 1, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert names(stale.parent) == ["a-b", "a-b.lock"]


@pytest.mark.posix
@pytest.mark.parametrize("env", [{}, {"UV_LINK_MODE": "symlink"}], ids=["copy", "symlink"])
def test_lone_build_lock_is_an_idle_unit(home, cache, tmp_path, now, env):
    group = cache / "environments-v2" / "g"
    group.mkdir(parents=True)
    lock = group / "h.lock"
    lock.write_text("")
    exe = fake_uv(tmp_path)
    assert chore(home, cache, now, uv_exe=exe, env=env).returncode == 0
    assert lock.exists()
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe, env=env)
    assert result.returncode == 0, result.stderr
    assert not group.exists()


@pytest.mark.posix
def test_orphan_archive_ages_out_after_pointer_gone(home, cache, tmp_path, now):
    archive = make_dir(cache / "archive-v0" / "a1")
    stamp(archive, now)
    pointer_dir = make_dir(cache / "wheels-v7" / "index" / "h")
    pointer = pointer_dir / "foo-1.0"
    pointer.symlink_to("../../../archive-v0/a1")
    exe = fake_uv(tmp_path)
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert not pointer_dir.exists() and archive.exists()
    assert chore(home, cache, now + 13 * DAY, uv_exe=exe).returncode == 0
    assert archive.exists()
    assert chore(home, cache, now + 15 * DAY, uv_exe=exe).returncode == 0
    assert not archive.exists()


@pytest.mark.posix
def test_known_root_entries_skipped(home, cache, tmp_path, now):
    cache.mkdir()
    for name in (".lock", ".gitignore", "CACHEDIR.TAG"):
        (cache / name).write_text("")
    lock = make_dir(cache / "git-v1" / "locks", "h")
    checkout = make_dir(cache / "git-v1" / "checkouts" / "h")
    database = make_dir(cache / "git-v1" / "db" / "h")
    exe = fake_uv(tmp_path)
    for at in (now, now + 3 * DAY):
        result = chore(home, cache, at, uv_exe=exe)
        assert result.returncode == 0 and "unknown" not in result.stderr
    assert lock.exists() and (cache / "CACHEDIR.TAG").exists() and (cache / ".gitignore").exists()
    assert not checkout.exists() and not database.exists()


@pytest.mark.posix
def test_tmp_entries_are_idle_units(home, cache, tmp_path, now):
    root_tmp = make_dir(cache / ".tmpABC")
    build_tmp = make_dir(cache / "builds-v0" / ".tmpXYZ")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    chore(home, cache, now + 1 * DAY, uv_exe=exe)
    assert root_tmp.exists() and build_tmp.exists()
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert not root_tmp.exists() and not build_tmp.exists()


@pytest.mark.posix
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
    exe = fake_uv(tmp_path, version)
    for at in (now, now + 3 * DAY):
        result = chore(home, cache, at, uv_exe=exe)
        assert result.returncode == 1
    assert unit.exists()


@pytest.mark.posix
def test_missing_and_failing_uv_are_errors(home, cache, tmp_path, now):
    unit = make_dir(cache / "builds-v0" / "x")
    for exe in (tmp_path / "nope", fake_uv(tmp_path, code=3)):
        for at in (now, now + 3 * DAY):
            assert chore(home, cache, at, uv_exe=exe).returncode == 1
    assert unit.exists()


@pytest.mark.posix
def test_cache_root_that_is_a_regular_file_is_an_error(home, tmp_path, now):
    root = tmp_path / "cache-file"
    root.write_text("x")
    result = chore(home, root, now, uv_exe=fake_uv(tmp_path))
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1 and root.read_text() == "x"
    assert f"{root} is not a directory" in result.stderr


@pytest.mark.posix
def test_reported_cache_root_that_is_a_regular_file_is_an_error(home, tmp_path, now):
    root = tmp_path / "cache-file"
    root.write_text("x")
    exe = _echo_cache_dir_uv(tmp_path, root)
    env = chore_env(home, now)
    result = run_chore("uv", home, {"chores": {"uv": {"executable": str(exe)}}}, env)
    assert result.returncode == 1 and root.read_text() == "x"
    assert f"{root} is not a directory" in result.stderr


@pytest.mark.posix
@pytest.mark.parametrize("printed", ["", "relative/cache"], ids=["empty", "relative"])
def test_uv_cache_dir_output_must_be_an_absolute_path(home, tmp_path, monkeypatch, now, printed):
    """An empty line would make the working directory the cache root."""
    cwd = make_dir(tmp_path / "cwd" / "builds-v0" / "x").parent.parent
    make_dir(cwd / "relative" / "cache" / "builds-v0" / "y")
    monkeypatch.chdir(cwd)
    exe = _echo_cache_dir_uv(tmp_path, printed)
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


@pytest.mark.posix
@pytest.mark.parametrize("name", SKIPPED_BUCKETS)
def test_symlinked_bucket_is_skipped_and_warned_once(home, cache, tmp_path, now, name):
    stale = make_dir(tmp_path / "elsewhere" / "a" / "b")
    stamp_tree(tmp_path / "elsewhere", now - 100 * DAY)
    cache.mkdir()
    (cache / name).symlink_to(tmp_path / "elsewhere")
    exe = fake_uv(tmp_path)
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    result = chore(home, cache, now + 20 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert stale.exists()
    assert result.stderr.count(f"{cache / name} is a symlink, so the chore skips it") == 1
    assert f"unknown uv cache entry {name}" not in result.stderr


@pytest.mark.posix
def test_a_failing_root_scan_is_one_error(home, cache, tmp_path, now):
    make_dir(cache / "builds-v0" / "x")
    cache.chmod(0o300)  # no read permission: the listing fails, the lock file can still open
    try:
        result = chore(home, cache, now, uv_exe=fake_uv(tmp_path))
    finally:
        cache.chmod(0o755)
    assert result.returncode == 1
    assert "freed 0 bytes in 0 units, 1 errors" in result.stderr, result.stderr


@pytest.mark.posix
def test_a_failing_archive_bucket_scan_is_one_error(home, cache, tmp_path, now):
    make_dir(cache / "archive-v0" / "a1")
    (cache / "archive-v0").chmod(0o300)
    try:
        result = chore(home, cache, now, uv_exe=fake_uv(tmp_path))
    finally:
        (cache / "archive-v0").chmod(0o755)
    assert result.returncode == 1
    assert "freed 0 bytes in 0 units, 1 errors" in result.stderr, result.stderr


def symlink_mode_env(mode, home):
    if mode == "env":
        return {"UV_LINK_MODE": "symlink"}
    toml = home / ".config" / "uv" / "uv.toml"
    toml.parent.mkdir(parents=True)
    toml.write_text('link-mode = "symlink"\n')
    return {}


@pytest.mark.posix
@pytest.mark.parametrize("mode", ["env", "uv.toml"])
def test_symlink_link_mode_keeps_all_archives(home, cache, tmp_path, now, mode):
    link, group_archive = link_archive(cache, "g", "l", "a1")
    orphan = make_dir(cache / "archive-v0" / "a2")
    stamp(orphan, now - 30 * DAY)
    build = make_dir(cache / "builds-v0" / "x")
    env = symlink_mode_env(mode, home)
    exe = fake_uv(tmp_path)
    for at in (now, now + 20 * DAY):
        result = chore(home, cache, at, uv_exe=exe, env=env)
        assert result.returncode == 0, result.stderr
    assert "kept every archive" in result.stderr
    assert link.is_symlink() and group_archive.exists() and orphan.exists()
    assert not build.exists()


@pytest.mark.posix
@pytest.mark.parametrize(
    "text",
    ["link-mode = = =", "[[[\n", "a = " + "[" * 200000, "a = " + "9" * 5000],
    ids=["garbage", "bad-table", "deeply-nested", "5000-digit-integer"],
)
def test_unparsable_uv_toml_means_symlink_mode(home, cache, tmp_path, now, text):
    orphan = make_dir(cache / "archive-v0" / "a2")
    toml = home / ".config" / "uv" / "uv.toml"
    write_toml(toml, text)
    exe = fake_uv(tmp_path)
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    result = chore(home, cache, now + 20 * DAY, uv_exe=exe)
    assert result.returncode == 0
    assert orphan.exists()
    assert result.stderr.count("WARNING") == 1 and str(toml) in result.stderr


@pytest.mark.posix
def test_bom_uv_toml_parses(home, uvchore):
    toml = home / ".config" / "uv" / "uv.toml"
    toml.parent.mkdir(parents=True)
    toml.write_bytes(b'\xef\xbb\xbflink-mode = "copy"\n')
    assert uvchore.symlink_link_mode() is False
    toml.write_bytes(b'\xef\xbb\xbf[pip]\nlink-mode = "symlink"\n')
    assert uvchore.symlink_link_mode() is True


@pytest.mark.posix
def test_oversized_uv_toml_is_a_warning_and_symlink_mode(home, uvchore, capsys):
    toml = home / ".config" / "uv" / "uv.toml"
    write_toml(toml, 'link-mode = "copy"\n' + "# padding\n" * 10000)
    assert toml.stat().st_size > uvchore.MAX_CONFIG_BYTES
    assert uvchore.symlink_link_mode() is True
    err = capsys.readouterr().err
    assert err.count("WARNING") == 1 and str(toml) in err


@pytest.mark.posix
def test_reading_uv_toml_keeps_its_atime(home, uvchore):
    toml = home / ".config" / "uv" / "uv.toml"
    write_toml(toml, 'link-mode = "copy"\n')
    os.utime(toml, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(toml).st_atime_ns
    assert uvchore.symlink_link_mode() is False
    assert os.stat(toml).st_atime_ns == before


@pytest.mark.posix
@pytest.mark.parametrize("variable", ["UV_CONFIG_FILE", "XDG_CONFIG_DIRS"])
def test_unreadable_uv_toml_means_symlink_mode(
    home, tmp_path, monkeypatch, uvchore, capsys, variable
):
    toml = tmp_path / "conf" / "uv" / "uv.toml"
    write_toml(toml, 'link-mode = "copy"\n')
    value = str(toml) if variable == "UV_CONFIG_FILE" else str(tmp_path / "conf")
    monkeypatch.setenv(variable, value)
    toml.chmod(0)
    try:
        assert uvchore.symlink_link_mode() is True
    finally:
        toml.chmod(0o644)
    assert str(toml) in capsys.readouterr().err


@pytest.mark.posix
def test_uv_toml_that_is_a_directory_means_symlink_mode(home, uvchore):
    (home / ".config" / "uv" / "uv.toml").mkdir(parents=True)
    assert uvchore.symlink_link_mode() is True


@pytest.mark.posix
@pytest.mark.parametrize(
    "variable, value",
    [
        ("XDG_CONFIG_DIRS", "rel"),
        ("XDG_CONFIG_DIRS", "/nonexistent-a:rel/dir"),
        ("UV_CONFIG_FILE", "rel.toml"),
    ],
)
def test_relative_config_path_means_symlink_mode(
    home, monkeypatch, uvchore, capsys, variable, value
):
    monkeypatch.setenv(variable, value)
    assert uvchore.symlink_link_mode() is True
    assert capsys.readouterr().err.count("WARNING") == 1


@pytest.mark.posix
def test_archive_shared_by_two_links_is_not_in_a_group(home, cache, tmp_path, now):
    _, archive = link_archive(cache, "g", "l", "a1")
    other = cache / "wheels-v7" / "index" / "h"
    other.mkdir(parents=True)
    (other / "p").symlink_to("../../../archive-v0/a1")
    exe = fake_uv(tmp_path)
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert archive.exists() and not other.exists()


@pytest.mark.posix
def test_uv_dry_run_changes_nothing(home, cache, tmp_path, now):
    link, _ = link_archive(cache, "g", "l", "a1")
    orphan = make_dir(cache / "archive-v0" / "a2")
    stamp(orphan, now - 30 * DAY)
    build = make_dir(cache / "builds-v0" / "x")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h", "p.whl")
    (pointer / "ptr").symlink_to("../../../archive-v0/a2")
    for path in (cache / "archive-v0" / "a1", pointer, build):
        stamp_tree(path, now - 1 * DAY)  # atime >= mtime: a reset would show
    state = config.state_dir() / "uv.json"
    state.parent.mkdir(parents=True)
    old = {str(p): now - 5 * DAY for p in (link, build, pointer)}
    state.write_text(json.dumps({"version": 1, "units": old, "extras": {}}))
    before, state_before = snapshot(cache), state.read_text()
    result = chore(
        home, cache, now + 20 * DAY, uv_exe=fake_uv(tmp_path), env={"HOUSEKEEPING_DRY_RUN": "1"}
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
    monkeypatch.setattr(module, "SYSTEM_CONFIG_DIR", tmp_path / "no-etc")
    monkeypatch.setattr(module, "DEFAULT_XDG_CONFIG_DIRS", str(tmp_path / "no-etc-xdg"))
    return module


def write_toml(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


SYMLINK = 'link-mode = "symlink"\n'
PIP_SYMLINK = '[pip]\nlink-mode = "symlink"\n'


@pytest.mark.posix
def test_link_mode_unset(home, uvchore):
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix
@pytest.mark.parametrize("text", [SYMLINK, PIP_SYMLINK], ids=["top", "pip"])
@pytest.mark.parametrize("source", ["user", "xdg-home", "xdg-dirs", "default-etc", "etc", "file"])
def test_link_mode_from_each_config_file(home, tmp_path, monkeypatch, uvchore, source, text):
    if source == "user":
        write_toml(home / ".config" / "uv" / "uv.toml", text)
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
    else:
        write_toml(tmp_path / "x.toml", text)
        monkeypatch.setenv("UV_CONFIG_FILE", str(tmp_path / "x.toml"))
    assert uvchore.symlink_link_mode() is True


@pytest.mark.posix
def test_link_mode_ignores_relative_xdg_home_and_copy_value(home, tmp_path, monkeypatch, uvchore):
    monkeypatch.chdir(tmp_path)
    write_toml(tmp_path / "rel" / "uv" / "uv.toml", SYMLINK)
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel")
    assert uvchore.symlink_link_mode() is False
    monkeypatch.delenv("XDG_CONFIG_HOME")
    write_toml(
        home / ".config" / "uv" / "uv.toml", 'link-mode = "copy"\n[pip]\nlink-mode = "copy"\n'
    )
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix
def test_pip_link_mode_keeps_all_archives(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a2")
    write_toml(home / ".config" / "uv" / "uv.toml", PIP_SYMLINK)
    exe = fake_uv(tmp_path)
    for at in (now, now + 20 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert orphan.exists()


# Unknown references -----


def run_twice(home, cache, tmp_path, now, later=20 * DAY):
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    return chore(home, cache, now + later, uv_exe=exe)


@pytest.mark.posix
def test_symlinked_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    elsewhere = tmp_path / "elsewhere"
    ptr = make_dir(elsewhere / "index" / "h")
    (ptr / "p").symlink_to(f"{cache}/archive-v0/a1")
    (cache / "wheels-v7").symlink_to(elsewhere)
    run_twice(home, cache, tmp_path, now)
    assert orphan.exists()


@pytest.mark.posix
def test_bucket_that_is_a_file_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    (cache / "sdists-v10").write_text("")
    run_twice(home, cache, tmp_path, now)
    assert orphan.exists()


@pytest.mark.posix
def test_symlinked_directory_in_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    elsewhere = make_dir(tmp_path / "elsewhere" / "g")
    (elsewhere / "l").symlink_to(f"{cache}/archive-v0/a1")
    (cache / "environments-v2").mkdir()
    (cache / "environments-v2" / "g").symlink_to(elsewhere)
    run_twice(home, cache, tmp_path, now)
    assert orphan.exists()


@pytest.mark.posix
def test_unreadable_directory_in_bucket_means_references_unknown(home, cache, tmp_path, now):
    orphan = make_dir(cache / "archive-v0" / "a1")
    hidden = make_dir(cache / "wheels-v7" / "index" / "h")
    hidden.chmod(0)
    try:
        result = run_twice(home, cache, tmp_path, now)
    finally:
        hidden.chmod(0o755)
    assert orphan.exists() and result.returncode == 1


@pytest.mark.posix
@pytest.mark.parametrize("bucket", ["wheels-v7", "environments-v2"])
def test_unreadable_bucket_is_one_error_though_two_reads_fail(home, cache, tmp_path, now, bucket):
    """The unit listing and the reference walk both read the bucket."""
    orphan = make_dir(cache / "archive-v0" / "a1")
    make_dir(cache / bucket / "g")
    (cache / bucket).chmod(0o300)
    try:
        result = run_twice(home, cache, tmp_path, now)
    finally:
        (cache / bucket).chmod(0o755)
    assert orphan.exists() and result.returncode == 1
    assert ", 1 errors" in result.stderr, result.stderr


@pytest.mark.posix
def test_a_root_that_was_reported_earlier_still_makes_the_listing_a_doubt(
    home, tmp_path, uvchore, now
):
    cache = make_dir(tmp_path / "cache" / "archive-v0" / "a1").parent.parent
    errors = Errors()
    ctx = SimpleNamespace(now=now, errors=errors, fail=errors.add)
    cache.chmod(0o300)  # no read permission: the listing fails
    try:
        children(cache, errors=errors)  # an earlier read of the root reported it
        c = uvchore.Cache(ctx, cache)
        c.scan_root()
    finally:
        cache.chmod(0o755)
    assert len(c.doubts) == 1 and "the listing of" in c.doubts[0]
    assert c.references() is None
    assert len(errors) == 1


@pytest.mark.posix
def test_unreadable_directory_in_environments_bucket_means_references_unknown(
    home, cache, tmp_path, now
):
    orphan = make_dir(cache / "archive-v0" / "a1")
    hidden = make_dir(cache / "environments-v2" / "g")
    hidden.chmod(0)
    try:
        result = run_twice(home, cache, tmp_path, now)
    finally:
        hidden.chmod(0o755)
    assert orphan.exists() and result.returncode == 1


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
    errors = Errors()
    ctx = SimpleNamespace(now=now, errors=errors, fail=errors.add)
    c = uvchore.Cache(ctx, cache)
    c.scan_root()
    assert c.references() is None
    assert len(errors) == 1 and bucket in errors[0]
    assert capsys.readouterr().err.count("the archive references are unknown") == 1


@pytest.mark.posix
def test_unknown_references_build_no_env_link_units(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    (cache / "sdists-v10").write_text("")
    run_twice(home, cache, tmp_path, now)
    assert link.is_symlink() and archive.exists()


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


@pytest.mark.posix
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
    exe = fake_uv(tmp_path)
    for at in (now, now + 20 * DAY):
        result = chore(home, root, at, uv_exe=exe)
        assert result.returncode == 0
        assert not pointer.exists() or at == now
    assert orphan.exists() and absolute.exists()  # the pointer went only on the last run
    assert not stale.exists() and "references are unknown" not in result.stderr


@pytest.mark.posix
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
    exe = fake_uv(tmp_path)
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


@pytest.mark.posix
def test_reported_symlinked_root_is_followed(home, tmp_path, now):
    real = tmp_path / "real"
    root = tmp_path / "cache"
    unit = make_dir(real / "builds-v0" / "x")
    root.symlink_to(real)
    exe = _echo_cache_dir_uv(tmp_path, root)
    for at in (now, now + 3 * DAY):
        env = chore_env(home, at)
        result = run_chore("uv", home, {"chores": {"uv": {"executable": str(exe)}}}, env)
        assert result.returncode == 0, result.stderr
    assert not unit.exists()
    assert f"{root} resolves to {real}" in result.stderr


@pytest.mark.posix
def test_symlinked_root_to_a_regular_file_is_an_error(home, tmp_path, now):
    target = tmp_path / "cache-file"
    target.write_text("x")
    root = tmp_path / "cache"
    root.symlink_to(target)
    result = chore(home, root, now, uv_exe=fake_uv(tmp_path))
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
    exe = fake_uv(tmp_path)
    for at in (now, now + 20 * DAY):
        result = chore(home, spelled, at, uv_exe=exe)
        assert result.returncode == 0, result.stderr
    assert held.exists() and not stale.exists()
    assert "references are unknown" not in result.stderr


# Evidence of shared archives -----


@pytest.mark.posix
def test_env_link_with_recently_read_shared_archive_kept(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    (pointer / "p").symlink_to("../../../archive-v0/a1")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert link.is_symlink() and pointer.exists() and archive.exists()
    assert chore(home, cache, now + 6 * DAY, uv_exe=exe).returncode == 0
    assert not link.is_symlink() and not pointer.exists()


@pytest.mark.posix
def test_env_link_and_build_lock_take_the_evidence_of_the_link(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    lock = build_lock(link)
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    (pointer / "p").symlink_to("../../../archive-v0/a1")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert link.is_symlink() and lock.exists()
    stamp(lock, now + 5 * DAY)  # uv opens the lock only to build: it is no use of the environment
    result = chore(home, cache, now + 6 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and archive.exists()


@pytest.mark.posix
def test_env_group_and_build_lock_take_the_evidence_of_link_and_archive(home, cache, tmp_path, now):
    link, archive = link_archive(cache, "g", "l", "a1")
    lock = build_lock(link)
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp(lock, now + 2 * DAY)  # uv opens the lock only to build: it is no use of the environment
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert not link.parent.exists() and not archive.exists()


@pytest.mark.posix
def test_pointer_kept_only_by_recent_archive_read(home, cache, tmp_path, now):
    archive = make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    (pointer / "p").symlink_to("../../../archive-v0/a1")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    assert chore(home, cache, now + 3 * DAY, uv_exe=exe).returncode == 0
    assert pointer.exists()


@pytest.mark.posix
def test_link_outside_the_archives_does_not_hide_the_archive_evidence(home, cache, tmp_path, now):
    archive = make_dir(cache / "archive-v0" / "a1")
    pointer = make_dir(cache / "wheels-v7" / "index" / "h")
    (pointer / "p").symlink_to("../../../archive-v0/a1")
    (pointer / "q").symlink_to(tmp_path / "elsewhere")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    stamp_tree(archive, now + 2 * DAY)
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    assert result.returncode == 0, result.stderr
    assert pointer.exists()


def test_shared_archive_is_looked_at_once(home, tmp_path, monkeypatch, uvchore, now):
    cache = tmp_path / "cache"
    make_dir(cache / "archive-v0" / "a1")
    for name in ("h1", "h2"):
        pointer = make_dir(cache / "wheels-v7" / "index" / name)
        (pointer / "p").symlink_to("../../../archive-v0/a1")
    looked = []
    real = uvchore.look
    monkeypatch.setattr(uvchore, "look", lambda p, **kw: looked.append(p) or real(p, **kw))
    ctx = SimpleNamespace(now=now, errors=Errors())
    c = uvchore.Cache(ctx, cache)
    c.scan_root()
    evidence = c.linked_evidence()
    for unit in c.deep(("wheels-v*",)):
        evidence(unit)
    assert looked.count(cache / "archive-v0" / "a1") == 1


# Removing an empty group directory -----


@pytest.fixture
def empty_group(cache):
    """An environment group directory that no run of the chore emptied."""
    group = cache / "environments-v2" / "g"
    group.mkdir(parents=True)
    return group


@pytest.mark.posix
def test_an_empty_group_dir_goes_once_it_is_idle(home, cache, tmp_path, now, empty_group):
    exe = fake_uv(tmp_path)
    for night, stays in ((now, True), (now + DAY, True), (now + 3 * DAY, False)):
        result = chore(home, cache, night, uv_exe=exe)
        assert result.returncode == 0, result.stderr
        assert empty_group.exists() is stays


@pytest.mark.posix
def test_a_dry_run_only_names_an_idle_empty_group_dir(home, cache, tmp_path, now, empty_group):
    exe = fake_uv(tmp_path)
    assert chore(home, cache, now, uv_exe=exe).returncode == 0
    dry = {"HOUSEKEEPING_DRY_RUN": "1"}
    result = chore(home, cache, now + 3 * DAY, uv_exe=exe, env=dry)
    assert result.returncode == 0, result.stderr
    assert f"would delete {empty_group}" in result.stderr
    assert empty_group.exists()


@pytest.mark.windows
@pytest.mark.parametrize("name", ["missing letter", "share", "missing share"])
def test_a_link_by_a_name_that_says_little_keeps_every_archive(
    cache, now, uvchore, monkeypatch, capsys, name
):
    monkeypatch.setattr(uvchore, "symlink_link_mode", lambda: False)  # else every archive stays
    held = make_dir(cache / "archive-v0" / "a1")
    stamp(held, now - 30 * DAY)
    link = make_dir(cache / "wheels-v7" / "index" / "h") / "p"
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


@pytest.mark.posix
def test_an_unknown_in_use_check_keeps_an_idle_empty_group_dir(
    home, cache, tmp_path, now, empty_group, uvchore, monkeypatch
):
    assert chore(home, cache, now, uv_exe=fake_uv(tmp_path)).returncode == 0

    def unknown():
        raise InUseUnknown("lsof failed")

    ctx = clean_with(uvchore, monkeypatch, cache, now + 3 * DAY, unknown)
    assert empty_group.exists()
    assert len(ctx.errors) == 1 and "nothing is deleted" in ctx.errors[0]


@pytest.mark.posix
@pytest.mark.parametrize("change", ["filled", "removed"])
def test_an_empty_group_dir_that_changes_before_its_delete_is_no_error(
    home, cache, tmp_path, now, empty_group, uvchore, monkeypatch, change
):
    """The change comes with the second in-use check, after the chore decided to delete."""
    assert chore(home, cache, now, uv_exe=fake_uv(tmp_path)).returncode == 0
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


@pytest.mark.posix
def test_failure_to_remove_emptied_group_dir_is_reported(home, cache, tmp_path, now):
    link, _ = link_archive(cache, "g", "l", "a1")
    exe = fake_uv(tmp_path)
    chore(home, cache, now, uv_exe=exe)
    bucket = cache / "environments-v2"
    bucket.chmod(0o555)
    try:
        result = chore(home, cache, now + 3 * DAY, uv_exe=exe)
    finally:
        bucket.chmod(0o755)
    assert result.returncode == 1 and "environments-v2/g" in result.stderr
    assert not link.is_symlink()


@pytest.mark.posix
@pytest.mark.parametrize(
    "version", ["uv 0.12.23", "uv 0.12.23 (abc 2026-01-01 x86_64-unknown-linux-gnu)"]
)
def test_min_uv_version_accepted(home, cache, tmp_path, now, version):
    unit = make_dir(cache / "builds-v0" / "x")
    exe = fake_uv(tmp_path, version)
    for at in (now, now + 3 * DAY):
        assert chore(home, cache, at, uv_exe=exe).returncode == 0
    assert not unit.exists()


@pytest.mark.posix
@pytest.mark.parametrize(
    "value", ["/nonexistent-a::/nonexistent-b", ":/nonexistent-a", "/nonexistent-a:", ":", ""]
)
def test_empty_xdg_config_dirs_entry_is_skipped(home, monkeypatch, uvchore, capsys, value):
    monkeypatch.setenv("XDG_CONFIG_DIRS", value)
    assert uvchore.symlink_link_mode() is False
    assert capsys.readouterr().err == ""


@pytest.mark.posix
@pytest.mark.parametrize(
    "text",
    ['pip = {\n  link-mode = "symlink",\n}\n', 'pip = { link-mode = "symlink", }\n'],
    ids=["multiline", "trailing-comma"],
)
def test_toml_11_pip_table_means_symlink_mode(home, uvchore, text):
    write_toml(home / ".config" / "uv" / "uv.toml", text)
    assert uvchore.symlink_link_mode() is True  # by parse or by fail safe, on any Python


BOGUS = "link-mode = = ="


@pytest.mark.posix
def test_explicit_config_file_is_the_only_file(home, tmp_path, monkeypatch, uvchore):
    write_toml(home / ".config" / "uv" / "uv.toml", BOGUS)
    write_toml(tmp_path / "dirs" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "dirs"))
    write_toml(tmp_path / "x.toml", 'link-mode = "copy"\n')
    monkeypatch.setenv("UV_CONFIG_FILE", str(tmp_path / "x.toml"))
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix
def test_first_existing_xdg_dirs_file_wins(home, tmp_path, monkeypatch, uvchore):
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", 'link-mode = "copy"\n')
    write_toml(tmp_path / "d2" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setenv("XDG_CONFIG_DIRS", f"{tmp_path / 'd1'}:{tmp_path / 'd2'}")
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix
def test_xdg_dirs_file_hides_etc_uv(home, tmp_path, monkeypatch, uvchore):
    write_toml(tmp_path / "d1" / "uv" / "uv.toml", 'link-mode = "copy"\n')
    write_toml(tmp_path / "etc" / "uv" / "uv.toml", BOGUS)
    monkeypatch.setattr(uvchore, "SYSTEM_CONFIG_DIR", tmp_path / "etc")
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "d1"))
    assert uvchore.symlink_link_mode() is False


@pytest.mark.posix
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


@pytest.mark.posix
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


@pytest.mark.posix
@pytest.mark.parametrize("kind", ["dangling", "devnull", "directory", "fifo"])
def test_etc_uv_file_that_is_not_regular_is_skipped(home, tmp_path, monkeypatch, kind):
    not_regular(tmp_path / "no-etc" / "uv" / "uv.toml", kind)
    result = link_mode_in_child(tmp_path)
    assert result.stdout == "False\n" and result.stderr == ""


@pytest.mark.posix
@pytest.mark.parametrize("variable", ["user", "UV_CONFIG_FILE"])
@pytest.mark.parametrize("kind", ["fifo", "devnull"])
def test_config_file_that_is_a_device_or_fifo_means_symlink_mode(
    home, tmp_path, monkeypatch, variable, kind
):
    path = home / ".config" / "uv" / "uv.toml"
    if variable == "UV_CONFIG_FILE":
        path = tmp_path / "explicit.toml"
        monkeypatch.setenv("UV_CONFIG_FILE", str(path))
    not_regular(path, kind)
    result = link_mode_in_child(tmp_path)
    assert result.stdout == "True\n"
    assert result.stderr.count("WARNING") == 1 and str(path) in result.stderr


@pytest.mark.posix
def test_fifo_swapped_in_after_the_check_is_not_read(home, tmp_path):
    fifo = home / ".config" / "uv" / "uv.toml"
    not_regular(fifo, "fifo")
    prelude = (
        f"real = os.stat\nos.stat = lambda p, *a, **k: real(sys.argv[1]) if str(p) == {str(fifo)!r}"
        " else real(p, *a, **k)"
    )
    result = link_mode_in_child(tmp_path, prelude)
    assert result.stdout == "True\n" and result.stderr.count("WARNING") == 1


@pytest.mark.posix
@pytest.mark.parametrize("system, expected", [(SYMLINK, True), ('link-mode = "copy"\n', False)])
@pytest.mark.parametrize("kind", ["dangling", "unreadable"])
def test_user_file_that_uv_treats_as_absent_is_skipped(
    home, tmp_path, monkeypatch, uvchore, capsys, kind, system, expected
):
    user = home / ".config" / "uv" / "uv.toml"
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


def _echo_cache_dir_uv(tmp_path, default):
    """A uv that reports its cache dir as UV_CACHE_DIR, or `default` when that is unset."""
    script = tmp_path / "bin" / "uv"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$1" = "--version" ]; then echo 'uv 0.13.1 (abc123 2026-10-14 aarch64-apple-darwin)'; fi
        if [ "$1" = "cache" ] && [ "$2" = "dir" ]; then echo "${{UV_CACHE_DIR:-{default}}}"; fi
        exit 0
        """)
    )
    script.chmod(0o755)
    return script


def _run_default_root(home, tmp_path, now, env):
    exe = _echo_cache_dir_uv(tmp_path, tmp_path / "default")
    for at in (now, now + 3 * DAY):
        result = run_chore(
            "uv", home, {"chores": {"uv": {"executable": str(exe)}}}, chore_env(home, at, env)
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.posix
def test_default_root_is_the_user_uv_cache_dir(home, tmp_path, now):
    user, private = tmp_path / "user", tmp_path / "private"
    user_unit = make_dir(user / "builds-v0" / "x")
    private_unit = make_dir(private / "builds-v0" / "y")
    default_unit = make_dir(tmp_path / "default" / "builds-v0" / "z")
    env = {"UV_CACHE_DIR": str(private), "HOUSEKEEPING_USER_UV_CACHE_DIR": str(user)}
    _run_default_root(home, tmp_path, now, env)
    assert not user_unit.exists()
    assert private_unit.exists() and default_unit.exists()


@pytest.mark.posix
def test_default_root_without_a_user_uv_cache_dir_is_the_uv_default(home, tmp_path, now):
    private = tmp_path / "private"
    private_unit = make_dir(private / "builds-v0" / "y")
    default_unit = make_dir(tmp_path / "default" / "builds-v0" / "z")
    _run_default_root(home, tmp_path, now, {"UV_CACHE_DIR": str(private)})
    assert not default_unit.exists()
    assert private_unit.exists()


@pytest.mark.posix
def test_config_root_wins_over_the_user_uv_cache_dir(home, tmp_path, now):
    user, root = tmp_path / "user", tmp_path / "root"
    user_unit = make_dir(user / "builds-v0" / "x")
    root_unit = make_dir(root / "builds-v0" / "y")
    exe = _echo_cache_dir_uv(tmp_path, tmp_path / "default")
    env = {"HOUSEKEEPING_USER_UV_CACHE_DIR": str(user)}
    for at in (now, now + 3 * DAY):
        result = chore(home, root, at, uv_exe=exe, env=env)
        assert result.returncode == 0, result.stderr
    assert not root_unit.exists() and user_unit.exists()


@pytest.mark.posix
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
