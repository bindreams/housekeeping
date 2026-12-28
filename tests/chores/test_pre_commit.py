import contextlib
import errno
import os
import sqlite3
import time
from pathlib import Path

import pytest
from conftest import (
    WINDOWS,
    deny_unlink,
    dll_in,
    fake_tool,
    hold_lock,
    loading,
    long_path,
    refuse,
    run_chore,
    simulate_now,
    stamp,
)
from dirfixtures import load_chore
from hookfixtures import (
    make_hook_repo,
    make_project,
    put,
    run,
    seed_state,
    snapshot,
    tool_env,
    tool_waits_for_lock,
    without,
)

from housekeeping import platform
from housekeeping.platform import InUse
from housekeeping.reap import Context
from housekeeping.units import Guard

DAY = 86400
SCHEMA = (
    "CREATE TABLE repos (repo TEXT NOT NULL, ref TEXT NOT NULL, path TEXT NOT NULL,"
    " PRIMARY KEY (repo, ref));"
    "CREATE TABLE configs (path TEXT NOT NULL, PRIMARY KEY (path));"
)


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
    return run_chore("pre-commit", home, {"chores": {"pre-commit": section}}, child_env)


def nights(home, now, **kw):
    """Two nights, 3 days apart. The second one may delete. Return the second result."""
    first = chore(home, now, **kw)
    assert first.returncode == 0, first.stderr
    return chore(home, now + 3 * DAY, **kw)


def unit(root, name="repoabc"):
    """A repository directory of the cache."""
    return put(root, name, "file").parent


def make_db(root, *rows):
    """A `db.db` with the pre-commit tables. Each row is (repo, ref, path)."""
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO repos VALUES (?, ?, ?)", rows)
        db.commit()


def paths_in(root):
    """The `path` column of the repos table and the configs table, read-only."""
    uri = (root / "db.db").as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        repos = sorted(r[0] for r in db.execute("SELECT path FROM repos"))
        configs = sorted(r[0] for r in db.execute("SELECT path FROM configs"))
    return repos, configs


def rows_in(root):
    """Every column of the repos table."""
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        return sorted(db.execute("SELECT * FROM repos"))


def night_in_process(monkeypatch, root, at):
    """Run the chore in this process, so that a test can refuse a step. Return the exit code."""
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("PRE_COMMIT_HOME", str(root))
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(at))
    with pytest.raises(SystemExit) as stop:
        load_chore("pre-commit").main()
    return stop.value.code


@pytest.fixture
def project(home, tmp_path):
    """A project with a hook from a local repository, and the environment that runs pre-commit."""
    env = tool_env(tmp_path, home)
    hooks = tmp_path / "hooks-src"
    rev = make_hook_repo(env, hooks)
    return env, make_project(env, tmp_path / "project", hooks, rev)


def pre_commit(env, cwd, *args):
    return run(["pre-commit", *args], env, cwd)


# Real pre-commit -----


@pytest.mark.precommit
def test_pre_commit_repo_reaped_with_db_rows(home, tmp_path, project, now):
    env, work = project
    root = Path(env["PRE_COMMIT_HOME"])
    pre_commit(env, work, "run", "--all-files")
    (cloned,) = [p for p in root.iterdir() if p.name.startswith("repo")]
    repos, configs = paths_in(root)
    assert repos == [str(cloned)] and configs
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.execute("INSERT INTO repos VALUES ('other', 'ref', '/elsewhere')")
        db.commit()
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not cloned.exists()
    assert paths_in(root) == (["/elsewhere"], configs)
    again = pre_commit(env, work, "run", "--all-files")
    assert "Passed" in again.stdout, again.stdout
    assert len(paths_in(root)[0]) == 2


@pytest.mark.precommit
def test_pre_commit_clones_nothing_after_a_refused_move(home, tmp_path, project, now, monkeypatch):
    env, work = project
    root = Path(env["PRE_COMMIT_HOME"])
    pre_commit(env, work, "run", "--all-files")
    (cloned,) = root.glob("repo*")
    assert chore(home, now, root=root).returncode == 0
    refuse(monkeypatch, cloned, PermissionError(errno.EACCES, "denied", str(cloned)))
    assert night_in_process(monkeypatch, root, now + 3 * DAY) == 1
    again = pre_commit(env, work, "run", "--all-files")
    assert "Passed" in again.stdout, again.stdout
    assert list(root.glob("repo*")) == [cloned]


@pytest.mark.precommit
def test_pre_commit_lock_kind(home, tmp_path, project):
    """pre-commit waits on a held flock of `<cache>/.lock`, so the chore takes the same kind.

    An empty cache has no db.db, so the first command takes the lock to create it.
    """
    env, work = project
    root = Path(env["PRE_COMMIT_HOME"])
    output = tool_waits_for_lock(
        ["pre-commit", "run", "--all-files"],
        env,
        work,
        root / ".lock",
        "Locking pre-commit directory",
    )
    assert "Passed" in output, output


@pytest.mark.precommit
def test_pre_commit_rows_deleted_through_symlinked_home(home, tmp_path, now):
    """pre-commit stores real paths. The chore reaches the cache through a symlink."""
    real = tmp_path / "real-home"
    real.mkdir()
    link = tmp_path / "link-home"
    link.symlink_to(real)
    root = link / ".cache" / "pre-commit"
    env = tool_env(tmp_path, link, pre_commit_home=root)
    hooks = tmp_path / "hooks-src"
    rev = make_hook_repo(env, hooks)
    work = make_project(env, tmp_path / "project", hooks, rev)
    pre_commit(env, work, "run", "--all-files")
    (cloned,) = [p for p in root.iterdir() if p.name.startswith("repo")]
    assert paths_in(root)[0] == [str(real / ".cache" / "pre-commit" / cloned.name)]
    # No PRE_COMMIT_HOME and no XDG_CACHE_HOME: the chore finds the cache below HOME.
    result = nights(link, now)
    assert result.returncode == 0, result.stderr
    assert not cloned.exists()
    assert paths_in(root)[0] == []


@pytest.mark.precommit
def test_pre_commit_dry_run_changes_nothing(home, tmp_path, project, now):
    """No file below the cache, the fake home or the tool directories changes in a dry run.

    The snapshot comes before any chore run. The state file that makes the repository idle
    is written by hand, so the dry run is the only chore run.
    """
    env, work = project
    root = Path(env["PRE_COMMIT_HOME"])
    pre_commit(env, work, "run", "--all-files")
    stamp(put(root, "patch1"), now - 100 * DAY)
    cloned = [p for p in root.iterdir() if p.name.startswith("repo")]
    assert cloned
    seed_state(home, "pre-commit", cloned, now - 30 * DAY)
    watched = (home, root, tmp_path / "xdg-cache", tmp_path / "xdg-data", tmp_path / "xdg-config")
    db_before = (root / "db.db").read_bytes()  # first: a read can move the atime of the snapshot
    before = without(home, snapshot(*watched), ".config", ".local")
    result = chore(home, now + 3 * DAY, root=root, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("would delete") >= 2, result.stderr
    assert without(home, snapshot(*watched), ".config", ".local") == before
    assert (root / "db.db").read_bytes() == db_before


# Fake trees: no pre-commit needed -----


def test_units_are_the_repo_directories_and_the_patch_files(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    gone = [unit(root, "repoa"), unit(root, "repob")]
    kept = [
        put(root, "README"),
        put(root, "other", "x"),
        put(root, "patchdir", "x"),  # a patch is a file
        put(root, "db.db"),
    ]
    stamp(put(root, "patchdir", "x"), now - 100 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not any(p.exists() for p in gone)
    assert all(p.exists() for p in kept)


def test_patches_kept_for_ninety_days(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    young = put(root, "patch1")
    older = put(root, "patch2")
    stamp(young, now - 89 * DAY)
    stamp(older, now - 91 * DAY)
    result = chore(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert young.exists() and not older.exists()


def test_busy_lock_finishes_without_deletions(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("repo", "ref", str(folder)))
    patch = put(root, "patch1")
    stamp(patch, now - 100 * DAY)
    with hold_lock(root / ".lock"):
        result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert folder.exists() and patch.exists()
    assert paths_in(root)[0] == [str(folder)]
    assert "pre-commit holds the cache lock" in result.stderr
    assert "deleted" not in result.stderr
    after = nights(home, now + 10 * DAY, root=root)
    assert after.returncode == 0, after.stderr
    assert not folder.exists() and not patch.exists()
    assert paths_in(root)[0] == []


def test_pre_commit_missing_db_never_created(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists()
    assert not (root / "db.db").exists()
    assert result.stderr.count("db.db is missing") == 1


@pytest.mark.posix  # no search permission
def test_a_db_that_cannot_be_looked_at_is_not_a_missing_one(tmp_path):
    """The database was fine when the chore decided, and is out of reach at the delete."""
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("repo", "ref", str(folder)))
    module, ctx = load_chore("pre-commit"), Context.start("pre-commit")
    root.chmod(0o600)
    try:
        delete = module.forgetter(ctx, Guard(ctx), root / "db.db")
        assert delete(folder) == "db error"
    finally:
        root.chmod(0o700)
        ctx.close()
    assert len(ctx.errors) == 1


@pytest.mark.windows
def test_a_db_below_a_name_with_a_final_dot_is_not_missing(home, tmp_path, now):
    """SQLite drops the dot and finds no file, but the file is there, and can hold rows."""
    root = tmp_path / "dot." / "pc"
    folder = unit(long_path(root))
    (folder.parent / "db.db").touch()
    result = nights(home, now, root=root)
    assert result.returncode == 1, result.stderr
    assert folder.exists() and "db.db" in result.stderr


@pytest.mark.parametrize("content", ["garbage that is no database", ""])
def test_pre_commit_unusable_db_counts_as_no_rows(home, tmp_path, now, content):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    (root / "db.db").write_text(content)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists()
    assert (root / "db.db").read_text() == content


def test_pre_commit_db_without_repos_table_counts_as_no_rows(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.execute("CREATE TABLE other (x)")
        db.commit()
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists()
    assert result.stderr.count("db.db has no repos table") == 1


def test_pre_commit_busy_db_keeps_unit(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("repo", "ref", str(folder)))
    first = chore(home, now, root=root)
    assert first.returncode == 0, first.stderr
    blocker = sqlite3.connect(root / "db.db", isolation_level=None)
    try:
        blocker.execute("BEGIN EXCLUSIVE")
        result = chore(home, now + 3 * DAY, root=root)
    finally:
        blocker.close()
    assert result.returncode == 0, result.stderr
    assert folder.exists()
    assert "db busy" in result.stderr
    assert paths_in(root)[0] == [str(folder)]
    later = chore(home, now + 4 * DAY, root=root)
    assert later.returncode == 0, later.stderr
    assert not folder.exists() and paths_in(root)[0] == []


def test_pre_commit_other_db_error_keeps_unit_and_fails(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.execute("CREATE TABLE repos (other)")  # DELETE ... WHERE path fails: no such column
        db.commit()
    result = nights(home, now, root=root)
    assert result.returncode == 1
    assert folder.exists()
    assert "db.db" in result.stderr and "ERROR" in result.stderr


def test_pre_commit_unusable_db_is_one_error_for_all_repos(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folders = [unit(root, name) for name in ("repoa", "repob", "repoc")]
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.execute("CREATE TABLE repos (other)")
        db.commit()
    result = nights(home, now, root=root)
    assert result.returncode == 1
    assert all(f.exists() for f in folders)
    assert "1 errors" in result.stderr, result.stderr
    assert result.stderr.count("no such column") == 1, result.stderr


def make_fifo(path):
    os.mkfifo(path)


def make_directory(path):
    path.mkdir()


def make_symlink(path):
    real = path.parent.parent / "real.db"
    with contextlib.closing(sqlite3.connect(real)) as db:
        db.executescript(SCHEMA)
        db.commit()
    path.symlink_to(real)


@pytest.mark.parametrize(
    "make",
    [pytest.param(make_fifo, marks=pytest.mark.posix), make_directory, make_symlink],
)
def test_pre_commit_db_that_is_no_regular_file_keeps_every_repo(home, tmp_path, now, make):
    """A FIFO could hang the job, and a symlink would be written through. Nothing is opened."""
    root = tmp_path / "pre-commit"
    folders = [unit(root, "repoa"), unit(root, "repob")]
    make(root / "db.db")
    watched = [root / "db.db", *tmp_path.glob("real.db")]  # the symlink and what it points to

    def state():
        return [(i.st_mode, i.st_size, i.st_mtime_ns) for i in map(os.lstat, watched)]

    before = state()
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert all(f.exists() for f in folders)
    assert state() == before
    assert result.stderr.count("db.db is not a regular file") == 1, result.stderr


def test_pre_commit_uri_with_percent_and_hash(home, tmp_path, now):
    name = "100%25 a#b c" if WINDOWS else "100%25 a#b ?c"  # Windows refuses `?`
    root = tmp_path / name / "pre-commit"
    folder = unit(root)
    make_db(root, ("repo", "ref", os.path.realpath(folder)), ("keep", "ref", "/elsewhere"))
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists()
    assert paths_in(root)[0] == ["/elsewhere"]


def test_pre_commit_deletes_only_the_rows_of_the_unit(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    folder = unit(root, "repoa")
    near = unit(root, "repoab")
    make_db(
        root,
        ("a", "1", os.path.realpath(folder)),
        ("b", "1", os.path.realpath(near) + "x"),
        ("c", "1", "/elsewhere/repoa"),
    )
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert paths_in(root)[0] == sorted([os.path.realpath(near) + "x", "/elsewhere/repoa"])


def test_pre_commit_row_stored_through_a_symlinked_spelling_is_deleted(home, tmp_path, now):
    """The cache was once reached through a symlink, so pre-commit stored that spelling."""
    root = tmp_path / "real" / "pre-commit"
    folder = unit(root)
    other = unit(root, "repoother")
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real")
    make_db(
        root,
        ("a", "1", str(alias / "pre-commit" / "repoabc")),
        ("b", "1", str(alias / "pre-commit" / "repoother")),
    )
    for path in (other, other / "file"):
        stamp(path, now + 2 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists() and other.exists()
    assert paths_in(root)[0] == [str(alias / "pre-commit" / "repoother")]


@pytest.mark.macos
def test_pre_commit_row_stored_in_another_case_is_deleted(home, tmp_path, now):
    root = tmp_path / "PreCommit"
    folder = unit(root)
    spelled = tmp_path / "precommit"
    assert spelled.exists(), "the test volume must ignore case"
    make_db(root, ("a", "1", str(spelled / "repoabc")), ("b", "1", "/elsewhere/repoabc"))
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists()
    assert paths_in(root)[0] == ["/elsewhere/repoabc"]


REFUSALS = [PermissionError(errno.EACCES, "denied"), InUse(errno.EBUSY, "in use")]


@pytest.mark.parametrize("error", REFUSALS, ids=["denied", "in use"])
def test_a_refused_move_puts_the_rows_back_whole(home, tmp_path, now, monkeypatch, capsys, error):
    root, alias = tmp_path / "pre-commit", tmp_path / "alias"
    folder = unit(root)
    alias.symlink_to(root)
    make_db(root, ("a", "1", str(folder)), ("b", "2", str(alias / "repoabc")), ("c", "3", "/other"))
    with contextlib.closing(sqlite3.connect(root / "db.db")) as db:
        db.execute("ALTER TABLE repos ADD COLUMN newer")  # a later pre-commit may add one
        db.execute("UPDATE repos SET newer = 'x' || ref")
        db.commit()
    rows = rows_in(root)
    assert chore(home, now, root=root).returncode == 0
    at_the_move = []
    refuse(monkeypatch, folder, error, before=lambda: at_the_move.extend(rows_in(root)))
    code = night_in_process(monkeypatch, root, now + 3 * DAY)
    assert at_the_move == [
        ("c", "3", "/other", "x3")
    ]  # a crash here leaves no row without a directory
    assert folder.exists() and rows_in(root) == rows
    log = capsys.readouterr().err
    if isinstance(error, InUse):
        assert code == 0 and f"kept {folder}: in use" in log
    else:
        assert code == 1 and f"{folder}: {error}" in log and "1 errors" in log


def test_an_interrupt_during_the_move_puts_the_rows_back(home, tmp_path, now, monkeypatch):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    row = ("a", "1", str(folder))
    make_db(root, row)
    assert chore(home, now, root=root).returncode == 0
    at_the_move = []
    look = lambda: at_the_move.append(rows_in(root))
    refuse(monkeypatch, folder, KeyboardInterrupt(), before=look)
    with pytest.raises(KeyboardInterrupt):
        night_in_process(monkeypatch, root, now + 3 * DAY)
    assert at_the_move == [[]] and folder.exists() and rows_in(root) == [row]


def test_rows_that_cannot_go_back_are_an_error_that_names_the_repository(
    home, tmp_path, now, monkeypatch, capsys
):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("a", "1", str(folder)))
    assert chore(home, now, root=root).returncode == 0
    with contextlib.closing(sqlite3.connect(root / "db.db", isolation_level=None)) as blocker:
        busy = lambda: blocker.execute("BEGIN EXCLUSIVE")
        refuse(monkeypatch, folder, InUse(errno.EBUSY, "in use"), before=busy)
        assert night_in_process(monkeypatch, root, now + 3 * DAY) == 1
    assert folder.exists()
    log = capsys.readouterr().err
    assert f"{folder}: its rows cannot go back into db.db: database is locked" in log


def test_a_repository_that_moved_but_is_not_fully_deleted_gets_no_rows_back(
    home, tmp_path, now, monkeypatch
):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("a", "1", str(folder)))
    assert chore(home, now, root=root).returncode == 0
    deny_unlink(monkeypatch, root, "file")
    assert night_in_process(monkeypatch, root, now + 3 * DAY) == 1
    assert not folder.exists() and rows_in(root) == []


def test_a_directory_that_cannot_be_looked_at_gets_its_rows_back(
    home, tmp_path, now, monkeypatch, capsys
):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    row = ("a", "1", str(folder))
    make_db(root, row)
    assert chore(home, now, root=root).returncode == 0
    real = platform.lstat

    def lstat(path, **kwargs):
        if Path(path) == folder:
            raise OSError(errno.EIO, "unreadable", str(path))
        return real(path, **kwargs)

    now_unreadable = lambda: monkeypatch.setattr(platform, "lstat", lstat)
    refuse(monkeypatch, folder, PermissionError(errno.EACCES, "denied"), before=now_unreadable)
    assert night_in_process(monkeypatch, root, now + 3 * DAY) == 1
    assert folder.exists() and rows_in(root) == [row]
    assert "unreadable" in capsys.readouterr().err


@pytest.mark.posix  # no search permission
def test_rows_that_cannot_go_back_into_an_unsearchable_cache_are_an_error(
    home, tmp_path, now, monkeypatch, capsys
):
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("a", "1", str(folder)))
    assert chore(home, now, root=root).returncode == 0
    unsearchable = lambda: root.chmod(0o600)
    refuse(monkeypatch, folder, PermissionError(errno.EACCES, "denied"), before=unsearchable)
    try:
        assert night_in_process(monkeypatch, root, now + 3 * DAY) == 1
    finally:
        root.chmod(0o700)
    assert f"{folder}: its rows cannot go back into db.db" in capsys.readouterr().err


@pytest.mark.windows
def test_an_open_data_file_keeps_the_repository_and_its_rows(home, tmp_path, now):
    root = tmp_path / "pc"
    folder = unit(root)
    make_db(root, ("a", "1", str(folder)))
    with open(folder / "file"):
        result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert f"kept {folder}: in use" in result.stderr
    assert (folder / "file").exists() and rows_in(root) == [("a", "1", str(folder))]


@pytest.mark.windows
def test_a_repository_with_a_loaded_dll_keeps_its_rows_until_the_process_ends(home, tmp_path, now):
    root = tmp_path / "pc"
    dll, venv = dll_in(unit(root)), tmp_path / "venv.dll"
    os.link(dll, venv)
    row = str(dll.parent)
    make_db(root, ("a", "1", row))
    with loading(venv):
        result = nights(home, now, root=root)
        assert result.returncode == 0, result.stderr
        assert f"kept {dll.parent}: in use" in result.stderr
        assert dll.exists() and paths_in(root)[0] == [row]
    result = chore(home, now + 6 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert not dll.parent.exists() and paths_in(root)[0] == []


@pytest.mark.windows
def test_a_row_that_cannot_be_opened_keeps_no_other_repository(home, tmp_path, now):
    from test_platform_windows import unopenable

    root, elsewhere = tmp_path / "pc", tmp_path / "locked" / "repoabc"
    repo = unit(root)
    elsewhere.mkdir(parents=True)
    make_db(root, ("a", "1", str(repo)), ("b", "1", str(elsewhere)))
    with unopenable(elsewhere):
        result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not repo.exists() and paths_in(root)[0] == [str(elsewhere)]


@pytest.mark.parametrize("where", ["config-root", "pre-commit-home", "xdg", "default"])
def test_cache_root_resolution(home, tmp_path, now, where):
    chosen = {
        "config-root": tmp_path / "chosen",
        "pre-commit-home": tmp_path / "chosen",
        "xdg": tmp_path / "xdg" / "pre-commit",
        "default": home / ".cache" / "pre-commit",
    }[where]
    env = {
        "config-root": {"PRE_COMMIT_HOME": str(tmp_path / "decoy-home")},
        "pre-commit-home": {
            "PRE_COMMIT_HOME": str(chosen),
            "XDG_CACHE_HOME": str(tmp_path / "decoy-xdg"),
        },
        "xdg": {"XDG_CACHE_HOME": str(tmp_path / "xdg")},
        "default": {},
    }[where]
    decoys = [unit(tmp_path / "decoy-home"), unit(home / ".cache" / "pre-commit")]
    if where == "default":
        decoys.pop()
    stale = unit(chosen)
    root = chosen if where == "config-root" else None
    result = nights(home, now, root=root, env=env)
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert all(p.exists() for p in decoys)


@pytest.mark.parametrize("variable", ["PRE_COMMIT_HOME", "XDG_CACHE_HOME", "root"])
def test_relative_root_is_an_error(home, tmp_path, now, variable):
    folder = unit(tmp_path / "relative" / "pre-commit")
    if variable == "root":
        result = chore(home, now, root="relative")
    else:
        result = chore(home, now, env={variable: "relative"})
    assert result.returncode == 1
    assert folder.exists()


def test_empty_pre_commit_home_and_xdg_cache_home_count_as_unset(home, tmp_path, now):
    stale = unit(home / ".cache" / "pre-commit")
    result = nights(home, now, env={"PRE_COMMIT_HOME": "", "XDG_CACHE_HOME": ""})
    assert result.returncode == 0, result.stderr
    assert not stale.exists()


def test_missing_root_is_no_error(home, tmp_path, now):
    assert nights(home, now, root=tmp_path / "nope").returncode == 0
    assert not (tmp_path / "nope").exists()


def test_symlinked_root_is_followed_and_a_symlink_below_it_is_skipped(home, tmp_path, now):
    real = tmp_path / "real"
    folder = unit(real)
    target = unit(tmp_path / "elsewhere")
    (real / "repolink").symlink_to(target)
    root = tmp_path / "pre-commit"
    root.symlink_to(real)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not folder.exists() and target.exists()
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count(f"{real / 'repolink'} is a symlink") == 1


def test_symlinked_root_deletes_the_rows_of_either_spelling(home, tmp_path, now):
    """pre-commit stores the real path. A row may also hold the spelling through the symlink."""
    real = tmp_path / "real"
    root = tmp_path / "pre-commit"
    root.symlink_to(real)
    first = unit(real, "repoabc")
    second = unit(real, "repodef")
    other = unit(real, "repoother")
    make_db(
        real,
        ("a", "1", str(first)),
        ("b", "1", str(root / "repodef")),
        ("c", "1", str(other)),
    )
    for path in (other, other / "file"):
        stamp(path, now + 2 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not first.exists() and not second.exists() and other.exists()
    assert paths_in(real)[0] == [str(other)]


def test_symlink_unit_is_never_followed(home, tmp_path, now):
    root = tmp_path / "pre-commit"
    root.mkdir()
    target = unit(tmp_path / "elsewhere")
    (root / "repolink").symlink_to(target)
    (root / "patchlink").symlink_to(target / "file")
    stamp(root / "patchlink", now - 100 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert os.path.lexists(root / "repolink") and os.path.lexists(root / "patchlink")
    assert target.exists()
    for name in ("repolink", "patchlink"):
        assert result.stderr.count(f"{root / name} is a symlink") == 1, result.stderr


def test_the_chore_never_runs_pre_commit(home, tmp_path, now):
    """A `pre-commit` on PATH that records a call would show it."""
    fake = fake_tool(tmp_path / "bin" / "pre-commit", {})
    root = tmp_path / "pre-commit"
    folder = unit(root)
    make_db(root, ("repo", "ref", str(folder)))
    result = nights(
        home, now, root=root, env={"PATH": f"{fake.path.parent}{os.pathsep}{os.environ['PATH']}"}
    )
    assert result.returncode == 0, result.stderr
    assert fake.calls == [] and not folder.exists()
