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
from housekeeping.inuse import canonical
from housekeeping.locks import try_lock
from housekeeping.mode import dry_run
from housekeeping.reap import Context, finish, reap
from housekeeping.units import Unit, children, resolve_root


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
    if not ctx.check_roots(root) or not real_dir(ctx, root):
        finish(ctx)
    with try_lock(root / ".lock", "flock", create=not dry_run()) as free:
        if not free:
            log.info("kept: pre-commit holds the cache lock")
            finish(ctx)
        clean(ctx, root)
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
    if not os.path.isabs(path):
        ctx.fail(f"pre-commit: {name} must be an absolute path, not {given!r}.")
        return None
    return Path(path)


def clean(ctx: Context, root: Path) -> None:
    repos: list[Unit] = []
    patches: list[Unit] = []
    for path in children(root, errors=ctx.errors):
        if not path.name.startswith(("repo", "patch")):
            continue
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            ctx.fail(f"{path}: {error}")
            continue
        if stat.S_ISLNK(mode):
            log.warning(f"{path} is a symlink, so the chore skips it")
        elif path.name.startswith("repo") and stat.S_ISDIR(mode):
            repos.append(path)
        elif path.name.startswith("patch") and stat.S_ISREG(mode):
            patches.append(path)
    db = root / "db.db"
    kept = db_problem(ctx, db) if repos else None
    reap(ctx, repos, idle=TRACKED, delete=forgetter(ctx, db), keep=lambda _: kept)
    reap(ctx, patches, age=RESCUE)


def db_problem(ctx: Context, db: Path) -> str | None:
    """The reason to keep every repository, or None. A missing file is no problem: no rows.

    The rows cannot go, and a repository that goes without them breaks pre-commit. A FIFO
    or a device could hang the job, and sqlite would write through a symlink, so nothing
    but a regular file is opened.
    """
    try:
        mode = os.lstat(db).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        ctx.fail(f"{db}: {error}")
        return "db error"
    if stat.S_ISREG(mode):
        return None
    log.warning(f"{db} is not a regular file, so no repository goes tonight")
    return "db is not a regular file"


def forgetter(ctx: Context, db: Path) -> Callable[[Unit], bool | str]:
    """The delete step of a repository: its `db.db` rows first, then the directory."""

    def delete(unit: Unit) -> bool | str:
        trash.check_mounts(unit)  # a refused unit keeps its rows
        reason = drop_rows(ctx, db, unit)
        if reason:
            return reason
        trash.remove(unit, ctx.config)
        return True

    return delete


def drop_rows(ctx: Context, db: Path, unit: Path) -> str | None:
    """Delete the rows of `unit`. Return None if the unit may go, else the reason to keep it.

    A row may hold a spelling of the path that differs from the unit's (the cache was once
    reached through a symlink, or in another case). So both sides compare by canonical real
    path, the unit's taken before any rename, in one transaction. `mode=rw` never creates the
    file, and `timeout=0` never waits for a lock.
    """
    target = real_form(str(unit))
    try:
        uri = db.as_uri() + "?mode=rw"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn, conn:
            rows = conn.execute("SELECT rowid, path FROM repos").fetchall()
            stale = [(rowid,) for rowid, path in rows if target and real_form(path) == target]
            conn.executemany("DELETE FROM repos WHERE rowid = ?", stale)
    except sqlite3.Error as error:
        return judge(ctx, db, unit, error)
    return None


def real_form(path: object) -> str | None:
    """The canonical real path, or None for a database value that is no usable path."""
    if not isinstance(path, str):
        return None
    try:
        return canonical(os.path.realpath(path))
    except ValueError:  # an embedded NUL
        return None


def judge(ctx: Context, db: Path, unit: Path, error: sqlite3.Error) -> str | None:
    """Only a missing file, a file that is no database and a missing table mean "no rows"."""
    code = getattr(error, "sqlite_errorname", "")
    if code == "SQLITE_BUSY":
        return "db busy"
    if code == "SQLITE_CANTOPEN" and not os.path.lexists(db):
        why = f"{db.name} is missing"
    elif code == "SQLITE_NOTADB":
        why = f"{db.name} is not a database"
    elif "no such table: repos" in str(error):
        why = f"{db.name} has no repos table"
    else:
        ctx.fail(f"{db}: {error}")
        return "db error"
    log.info(f"{unit} has no rows to delete: {why}")
    return None


def real_dir(ctx: Context, path: Path) -> bool:
    """True if `path` is a real directory. A symlink is warned about, and a missing path is not."""
    try:
        mode = os.lstat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        ctx.fail(f"{path}: {error}")
        return False
    if stat.S_ISLNK(mode):
        log.warning(f"{path} is a symlink, so the chore skips it")
        return False
    return stat.S_ISDIR(mode)


if __name__ == "__main__":
    main()
