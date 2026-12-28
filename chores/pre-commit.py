#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the pre-commit cache. It never runs `pre-commit`, and it never runs `pre-commit gc`.

Config key: `root` (the cache directory). Default: `$PRE_COMMIT_HOME`, else
`${XDG_CACHE_HOME:-~/.cache}/pre-commit`.
pre-commit holds an flock on `<root>/.lock` to create `db.db` and to install a repository, not
to run a hook (tested). So the in-use check covers a running hook.
"""

import contextlib
import os
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

from housekeeping import RESCUE, TRACKED, log, trash
from housekeeping.mode import dry_run
from housekeeping.platform import canonical, realpath, try_lock
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Guard, Unit, Unreadable, children, resolve_root


def main() -> None:
    ctx = Context.start("pre-commit")
    ctx.keys({"root": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    if root is None:
        root = default_root(ctx)
    if root is None:
        finish(ctx)
    root = resolve_root(root)
    guard = Guard(ctx)
    if not ctx.check_roots(root) or not guard.real_dir(root):
        finish(ctx)
    with try_lock(root / ".lock", create=not dry_run()) as free:
        if not free:
            log.info("kept: pre-commit holds the cache lock")
            finish(ctx)
        clean(ctx, guard, root)
    finish(ctx)


def default_root(ctx: Context) -> Path | None:
    """The cache directory as pre-commit finds it. A relative path is an error.

    pre-commit takes the first non-empty of `PRE_COMMIT_HOME` and `XDG_CACHE_HOME`, and resolves
    a relative path against its working directory, which the chore cannot know.
    """
    if given := os.environ.get("PRE_COMMIT_HOME"):
        name, path = "PRE_COMMIT_HOME", given
    elif given := os.environ.get("XDG_CACHE_HOME"):
        name, path = "XDG_CACHE_HOME", os.path.join(given, "pre-commit")
    else:
        return Path.home() / ".cache" / "pre-commit"
    if not Path(path).is_absolute():
        ctx.fail(f"pre-commit: {name} must be an absolute path, not {given!r}.")
        return None
    return Path(path)


def clean(ctx: Context, guard: Guard, root: Path) -> None:
    repos: list[Unit] = []
    patches: list[Unit] = []
    for path in children(root, errors=ctx.errors):
        if not path.name.startswith(("repo", "patch")):
            continue
        kind = guard.kind(path)
        if path.name.startswith("repo") and kind == stat.S_IFDIR:
            repos.append(path)
        elif path.name.startswith("patch") and kind == stat.S_IFREG:
            patches.append(path)
    db = root / "db.db"
    kept = db_problem(guard, db) if repos else None
    reap(ctx, repos, idle=TRACKED, delete=forgetter(ctx, guard, db), keep=lambda _: kept)
    reap(ctx, patches, age=RESCUE)


def db_problem(guard: Guard, db: Path) -> str | None:
    """The reason to keep every repository, or None. A missing file is no problem: no rows.

    The rows cannot go, and a repository that goes without them breaks pre-commit. A FIFO
    or a device could hang the job, and sqlite would write through a symlink, so nothing
    but a regular file is opened.
    """
    try:
        mode = guard.mode(db, raises=True)
    except Unreadable:
        return "db error"
    if mode is None or stat.S_ISREG(mode):
        return None
    log.warning(f"{db} is not a regular file, so no repository goes tonight")
    return "db is not a regular file"


def forgetter(ctx: Context, guard: Guard, db: Path) -> Callable[[Unit], bool | str]:
    """The delete step of a repository: its `db.db` rows first, then the directory.

    A row without its directory breaks pre-commit, also after a crash between the two steps. When
    the directory cannot move, its rows go back. The caller holds pre-commit's lock, so
    pre-commit adds no such row meanwhile.
    """

    def delete(unit: Unit) -> bool | str:
        trash.check_mounts(unit)  # a refused unit keeps its rows
        rows = drop_rows(guard, db, unit)
        if isinstance(rows, str):
            return rows
        try:
            trash.remove(unit, ctx.config)
        except BaseException:
            if rows and not is_missing(guard, unit):
                put_back(ctx, db, unit, rows)
            raise
        return True

    return delete


def is_missing(guard: Guard, path: Path) -> bool:
    """Whether `path` is known to be missing. The guard reports one that cannot be looked at."""
    try:
        return guard.mode(path, raises=True) is None
    except Unreadable:
        return False


def connect(db: Path) -> contextlib.closing[sqlite3.Connection]:
    """`mode=rw` never creates the file, and `timeout=0` never waits for a lock."""
    return contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True, timeout=0))


def drop_rows(guard: Guard, db: Path, unit: Path) -> list[tuple] | str:
    """Delete the rows of `unit`. Return them if the unit may go, else the reason to keep it.

    A row may hold a spelling of the path that differs from the unit's (the cache was once
    reached through a symlink, or in another case). So both sides compare by canonical real
    path, the unit's taken before any rename, in one transaction.
    """
    target = canonical(realpath(unit))
    try:
        with connect(db) as conn, conn:
            rows = conn.execute("SELECT rowid, path, * FROM repos").fetchall()
            stale = [row for row in rows if real_form(row[1]) == target]
            conn.executemany("DELETE FROM repos WHERE rowid = ?", [row[:1] for row in stale])
    except sqlite3.Error as error:
        return judge(guard, db, unit, error) or []
    return [row[2:] for row in stale]


def put_back(ctx: Context, db: Path, unit: Path, rows: list[tuple]) -> None:
    """Insert the rows that `drop_rows` returned. A failure is an error of the run."""
    values = ", ".join("?" * len(rows[0]))
    try:
        with connect(db) as conn, conn:
            conn.executemany(f"INSERT INTO repos VALUES ({values})", rows)
    except sqlite3.Error as error:
        ctx.fail(f"{unit}: its rows cannot go back into {db.name}: {error}")


def real_form(path: object) -> str | None:
    """The canonical real path, or None for a database value that is no usable path.

    A path that cannot be opened is not the unit's: the unit has just been opened.
    """
    if not isinstance(path, str):
        return None
    try:
        return canonical(realpath(path))
    except (OSError, ValueError):  # ValueError: an embedded NUL
        return None


def judge(guard: Guard, db: Path, unit: Path, error: sqlite3.Error) -> str | None:
    """Only a missing file, a file that is no database and a missing table mean "no rows"."""
    code = getattr(error, "sqlite_errorname", "")
    if code == "SQLITE_BUSY":
        return "db busy"
    if code == "SQLITE_CANTOPEN" and is_missing(guard, db):
        why = f"{db.name} is missing"
    elif code == "SQLITE_NOTADB":
        why = f"{db.name} is not a database"
    elif "no such table: repos" in str(error):
        why = f"{db.name} has no repos table"
    else:
        guard.ctx.fail(f"{db}: {error}", db)
        return "db error"
    log.info(f"{unit} has no rows to delete: {why}")
    return None


if __name__ == "__main__":
    main()
