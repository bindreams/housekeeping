#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""Clean the uv cache. It never runs `uv cache prune`, which deletes every cached environment.

Config keys: `root` (the cache directory, default `uv cache dir`) and `executable` (the uv binary).
The default honours the user's `UV_CACHE_DIR`, which the runner passes as `HOUSEKEEPING_USER_UV_CACHE_DIR`.
The minimum supported uv is 0.12.23: from it, venv, pip install and run wait for a held cache `.lock`.
"""

import errno
import fnmatch
import os
import re
import stat
import sys
import tomllib
from collections import defaultdict
from collections.abc import Callable, Collection
from pathlib import Path, PureWindowsPath

import platformdirs  # a dependency of housekeeping

from housekeeping import TRACKED, UNTRACKED, log, platform
from housekeeping.errors import Errors
from housekeeping.evidence import Seen, last_used, look
from housekeeping.files import read_foreign
from housekeeping.mode import dry_run
from housekeeping.platform import try_lock
from housekeeping.reap import Context, finish, reap
from housekeeping.references import Archives, Doubt, unless_in_doubt
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.trash import Vanished
from housekeeping.units import (
    Group,
    Guard,
    Unit,
    Unreadable,
    at_depth,
    children,
    key,
    members,
    resolve_root,
    warn_symlink,
)

MIN_UV = (0, 12, 23)
_VERSION = re.compile(r"uv (\d+)\.(\d+)\.(\d+)(?: \(.*\))?")
_FILES = {".lock", ".gitignore", "CACHEDIR.TAG"}
_ENTRY_BUCKETS = ("builds-v*", "interpreter-v*", "python-v*", "binaries-v*", "osv-v*")
_POINTER_BUCKETS = ("wheels-v*", "sdists-v*")  # their entries hold pointers to archives
_DEPTH_BUCKETS = ("simple-v*", "flat-index-v*")
_REFERENCING = ("environments-v*", *_POINTER_BUCKETS)  # buckets that hold pointers to archives
# An entry of `environments-v*` that holds one of these is a virtual environment, finished or not: uv
# writes the first one before anything else and removes the second one last.
_ENVIRONMENT_MARKS = ("CACHEDIR.TAG", "pyvenv.cfg")


def main() -> None:
    ctx = Context.start("uv")
    ctx.keys({"root": str, "executable": str})
    root = ctx.path("root", None)
    if ctx.errors:
        finish(ctx)
    # The runner sets UV_CACHE_DIR to its private cache and passes the user's value separately.
    env = {name: value for name, value in os.environ.items() if name != "UV_CACHE_DIR"}
    if (user := os.environ.get("HOUSEKEEPING_USER_UV_CACHE_DIR")) is not None:
        env["UV_CACHE_DIR"] = user
    try:
        exe = tool("uv", ctx.section().get("executable"))
        check_version(run_tool(exe, "--version", env=env).stdout)
        if root is None:
            root = cache_dir(run_tool(exe, "cache", "dir", env=env).stdout)
    except (ToolNotFound, ToolFailed, ValueError) as error:
        ctx.fail(f"uv: {error}")
        finish(ctx)
    root = resolve_root(root)
    if not ctx.check_roots(root):
        finish(ctx)
    with try_lock(root / ".lock", create=not dry_run()) as free:
        if not free:
            log.info("kept: uv is in use")
            finish(ctx)
        clean(ctx, root)
    finish(ctx)


def cache_dir(output: str) -> Path:
    """The path that `uv cache dir` printed. An empty or relative path would name the working directory."""
    text = output.strip()
    if not os.path.isabs(text) or "\0" in text:
        raise ValueError(f"`uv cache dir` printed {text!r}, which is not an absolute path.")
    return Path(text)


def check_version(text: str) -> None:
    found = _VERSION.fullmatch(text.strip())
    if found is None:
        raise ValueError(f"Cannot read the uv version from {text.strip()!r}.")
    version = tuple(int(part) for part in found.groups())
    if version < MIN_UV:
        needed = ".".join(map(str, MIN_UV))
        raise ValueError(f"uv {'.'.join(map(str, version))} is older than {needed}.")


SYSTEM_CONFIG_DIR = Path("/etc")
DEFAULT_XDG_CONFIG_DIRS = "/etc/xdg"


MAX_CONFIG_BYTES = 65536  # a uv.toml is a few lines; a larger file is not one


def _load(path: Path) -> dict | None:
    """Parse a regular file. None means that `read_foreign` could not read it, and warned.

    A FIFO or a device is never opened: a read of a FIFO can block.
    """
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError("not a regular file")
    text = read_foreign(path, MAX_CONFIG_BYTES)
    if text is None:
        return None
    return tomllib.loads(text.removeprefix("\ufeff"))


def _sets_symlink(path: Path, *, user: bool = False) -> bool:
    """A file that exists but cannot be read or parsed counts as symlink mode (fail safe).

    uv skips a user file that it has no permission to read, so the chore skips it too. Not on
    Windows: `os.access` does not check the permissions there, so such a file counts as symlink mode.
    """
    if user and not os.access(path, os.R_OK):
        return False  # `read_foreign` would warn
    try:
        data = _load(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError, RecursionError) as error:
        if user and isinstance(error, PermissionError):
            return False
        log.warning(f"{path} cannot be used, so the chore assumes the symlink link mode: {error}")
        return True
    if data is None:
        return True
    pip = data.get("pip")
    return data.get("link-mode") == "symlink" or (
        isinstance(pip, dict) and pip.get("link-mode") == "symlink"
    )


def user_config(platform: str = sys.platform) -> Path:
    """The user's `uv.toml`, as `user_config_dir` in uv's `crates/uv-dirs/src/lib.rs` finds it.

    A ValueError is a relative place: uv resolves it against its working directory, which the
    chore cannot know. uv ignores a relative `XDG_CONFIG_HOME`.
    """
    if platform == "win32":
        base = os.environ.get("APPDATA") or platformdirs.user_data_dir(roaming=True)
        return _on_a_drive("APPDATA", base) / "uv" / "uv.toml"
    home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(home) if home and os.path.isabs(home) else Path.home() / ".config"  # XDG spec
    return base / "uv" / "uv.toml"


def system_config(platform: str = sys.platform) -> Path | None:
    """The system `uv.toml` that uv reads, or None: `system_config_file` in the same file of uv.

    Windows: `%SYSTEMDRIVE%\\ProgramData\\uv\\uv.toml`, none without the variable. Otherwise the first
    `<XDG_CONFIG_DIRS entry>/uv/uv.toml`, else `/etc/uv/uv.toml`.

    `os.path.isfile` tests a file as uv does: it follows a symlink, and a stat error means no file.
    At `/etc/uv`, a file that is not regular gives no symlink mode in uv either.

    A ValueError is a relative place, as in `user_config`. An entry counts only when uv gets to it.
    An empty entry is skipped, as uv skips it.
    """
    if platform == "win32":
        if (drive := os.environ.get("SYSTEMDRIVE")) is None:
            return None
        base = _on_a_drive("SYSTEMDRIVE", f"{drive}\\")  # it holds `C:`, without a separator
        path = base / "ProgramData" / "uv" / "uv.toml"
        return path if os.path.isfile(path) else None
    for entry in (os.environ.get("XDG_CONFIG_DIRS") or DEFAULT_XDG_CONFIG_DIRS).split(":"):
        if not entry:
            continue
        if not os.path.isabs(entry):
            raise ValueError(f"XDG_CONFIG_DIRS has the relative entry {entry!r}")
        path = Path(entry) / "uv" / "uv.toml"
        if os.path.isfile(path):
            return path
    path = SYSTEM_CONFIG_DIR / "uv" / "uv.toml"
    return path if os.path.isfile(path) else None


def _on_a_drive(variable: str, value: str) -> Path:
    if not PureWindowsPath(value).is_absolute():
        raise ValueError(f"{variable} gives the relative path {value!r}")
    return Path(value)


def symlink_link_mode() -> bool:
    """True when venvs outside the cache can link into the archives.

    The chore reads the files in the order that uv reads them: `UV_CONFIG_FILE` alone, or the
    user file and then the system file. A file that uv reads but the chore cannot read or find
    counts as symlink mode. A project file and `--link-mode` are not seen.
    """
    if os.environ.get("UV_LINK_MODE") == "symlink":
        return True
    try:
        if explicit := os.environ.get("UV_CONFIG_FILE"):
            if not os.path.isabs(explicit):
                raise ValueError(f"UV_CONFIG_FILE is the relative path {explicit!r}")
            return _sets_symlink(Path(explicit))
        if _sets_symlink(user_config(), user=True):
            return True
        system = system_config()
    except ValueError as error:
        log.warning(f"{error}, so the chore assumes the symlink link mode")
        return True
    return system is not None and _sets_symlink(system)


class Cache:
    """The layout of one uv cache and the pointers to its archives."""

    def __init__(self, ctx: Context, root: Path) -> None:
        self.ctx = ctx
        self.root = root
        self.links = Archives(root)
        self.guard = Guard(ctx, raises=True)  # an unknown state is a doubt, not a missing path
        self.dirs: dict[str, list[Path]] = defaultdict(list)  # bucket pattern -> directories
        self.environments: list[Path] = []  # the virtual environments in `environments-v*`
        self.groups: list[Path] = []  # its other directories, which hold pointers and build locks
        self.tmp: list[Path] = []
        self.doubts: list[str] = []
        self.build_locks: set[Path] = set()  # those that environment_units paired by name
        self._archives: list[Path] | None = None

    def scan_root(self) -> None:
        patterns = ("environments-v*", "archive-v*", "git-v*", *_ENTRY_BUCKETS)
        patterns += (*_POINTER_BUCKETS, *_DEPTH_BUCKETS)
        failed = Errors()  # local: it keeps a failure that the run reported before
        listed = children(self.root, errors=failed)
        self.ctx.errors.extend(failed)
        if failed:  # the walk cannot tell which entry it lost, and a lost bucket hides links
            self.doubts.append(f"the listing of {self.root} failed: {failed[0]}")
        for path in listed:
            name = path.name
            if name in _FILES:
                continue
            if fnmatch.fnmatchcase(name, ".tmp*"):
                self.tmp.append(path)
                continue
            pattern = next((p for p in patterns if fnmatch.fnmatchcase(name, p)), None)
            if pattern is None:
                log.info(f"unknown uv cache entry {name}")
                continue
            try:
                mode = self.guard.mode(path)
            except Unreadable:
                if pattern in _REFERENCING:
                    self.doubts.append(f"{path} cannot be read")
                continue
            if mode is None:
                continue
            if stat.S_ISDIR(mode):
                self.dirs[pattern].append(path)
            elif pattern in _REFERENCING:
                self.doubts.append(f"{path} is not a directory")
            elif stat.S_ISLNK(mode):
                warn_symlink(path)
            else:
                log.info(f"unknown uv cache entry {name}")
        self.scan_environments()

    def scan_environments(self) -> None:
        for bucket in self.dirs["environments-v*"]:
            for entry in children(bucket, dirs_only=True, errors=self.ctx.errors):
                try:
                    marks = [self.guard.mode(entry / name) for name in _ENVIRONMENT_MARKS]
                except Unreadable:
                    self.doubts.append(f"{entry} cannot be read")
                    continue
                is_environment = any(mark is not None for mark in marks)
                (self.environments if is_environment else self.groups).append(entry)

    def archives(self) -> list[Path]:
        """The real directories in the `archive-v*` buckets. The buckets are listed once per run."""
        if self._archives is None:
            self._archives = [
                archive
                for bucket in self.dirs["archive-v*"]
                for archive in children(bucket, dirs_only=True, errors=self.ctx.errors)
            ]
        return self._archives

    def references(self) -> dict[Path, list[Path]] | None:
        """Archive -> the pointers that name it. None if any doubt remains."""

        def scan() -> dict[Path, list[Path]]:
            if self.doubts:
                raise Doubt(self.doubts[0])
            refs = self.links.walk(
                [bucket for pattern in _REFERENCING for bucket in self.dirs[pattern]],
                files=True,
                gone=set(self.environments),
            )
            for environment in self.environments:  # no file in it is a pointer
                self.links.walk([environment], into=refs, other=self.links.outside(environment))
            self.links.check_names(refs, self.archives())
            return refs

        return unless_in_doubt(self.ctx, "uv", scan)

    def environment_units(
        self, refs: dict[Path, list[Path]] | None, symlinks: bool
    ) -> tuple[list[Unit], list[Unit], set[Path]]:
        """Return venvs, env groups and lone build locks, the link units, and the group dirs."""
        plain: list[Unit] = [*self.environments]
        linked: list[Unit] = []
        for entry in self.groups:
            listed = children(entry, errors=self.ctx.errors)
            names = {path.name for path in listed}
            links = [path for path in listed if not path.name.endswith(".lock")]
            # uv builds `<h>` under the lock `<h>.lock` and never removes it.
            # A lock without its `<h>` is left from a failed build.
            plain += [p for p in listed if p.name.endswith(".lock") and p.stem not in names]
            # Not known: an archive may have a user that the walk cannot see.
            known = refs is not None and not symlinks
            for link in links:
                lock = entry / f"{link.name}.lock"
                beside = (lock,) if lock.name in names else ()
                try:
                    archive = self.links.archive_of(link)
                except Doubt:  # a half-written file: it names no archive that could have a user
                    self.build_locks.update(beside)
                    plain.append(Group((link, *beside)))
                    continue
                except OSError as error:
                    if known:
                        self.ctx.fail(f"{link}: {error}", link)
                    else:
                        log.debug(f"{link}: {error}")
                    continue
                if archive is None or not known:
                    continue
                self.build_locks.update(beside)
                if refs.get(archive) == [link]:
                    plain.append(Group((link, archive, *beside)))
                else:
                    linked.append(Group((link, *beside)))
        return plain, linked, set(self.groups)

    def entries(self, pattern: str) -> list[Path]:
        return [
            entry
            for bucket in self.dirs[pattern]
            for entry in children(bucket, errors=self.ctx.errors)
        ]

    def deep(self, patterns: tuple[str, ...]) -> list[Path]:
        return [
            unit
            for pattern in patterns
            for bucket in self.dirs[pattern]
            for unit in at_depth(bucket, 2, errors=self.ctx.errors)
        ]

    def idle_units(
        self, refs: dict[Path, list[Path]] | None, symlinks: bool
    ) -> tuple[list[Unit], list[Unit], set[Path]]:
        """Return the plain units, the units that use an archive's evidence, and group dirs."""
        plain, linked, group_dirs = self.environment_units(refs, symlinks)
        plain += self.deep(_DEPTH_BUCKETS) + self.tmp
        for bucket in self.dirs["git-v*"]:
            for part in ("checkouts", "db"):
                plain += children(bucket / part, errors=self.ctx.errors)
        for pattern in _ENTRY_BUCKETS:
            plain += self.entries(pattern)
        return plain, linked + self.deep(_POINTER_BUCKETS), group_dirs

    def shows_use(self, unit: Unit) -> list[Path]:
        """The members of the unit whose times show a use of it."""
        # Every member but a build lock: uv opens one only to build, so it shows no use.
        return [path for path in members(unit) if path not in self.build_locks]

    def linked_evidence(self) -> Callable[[Unit], float | None]:
        """Evidence for a unit that points into archives: its own times and the archives' times.

        A use of the unit shows as a read of its archive, not of a symlink. The archive is looked
        at once per run, because a look re-arms the atime. What names no archive adds nothing:
        that it is a doubt is for `references` to say.
        """
        seen: dict[Path, Seen] = {}

        def archive_look(archive: Path) -> Seen:
            if archive not in seen:
                seen[archive] = look(archive, now=self.ctx.now, reset=not dry_run())
            return seen[archive]

        def named_by(path: Path) -> Collection[Path]:
            if stat.S_ISDIR(platform.lstat(path).st_mode):
                return self.links.walk([path], other=lambda _: None, files=True)
            try:
                archive = self.links.archive_of(path)
            except Doubt:
                return ()
            return () if archive is None else (archive,)

        def evidence(unit: Unit) -> float | None:
            paths = self.shows_use(unit)
            archives = dict.fromkeys(archive for path in paths for archive in named_by(path))
            looks = [look(path, now=self.ctx.now, reset=not dry_run()) for path in paths]
            looks += [archive_look(archive) for archive in archives]
            found, tracked = last_used(looks, now=self.ctx.now)
            if not tracked:
                log.info(f"kept {key(unit)}: atime is not tracked on this file system")
                return self.ctx.now
            return found

        return evidence


def clean(ctx: Context, root: Path) -> None:
    symlinks = symlink_link_mode()
    cache = Cache(ctx, root)
    cache.scan_root()
    refs = cache.references()
    plain, linked, group_dirs = cache.idle_units(refs, symlinks)
    done = reap(ctx, plain, idle=TRACKED, shows_use=cache.shows_use)
    done += reap(ctx, linked, idle=TRACKED, evidence=cache.linked_evidence())
    emptied = {path.parent for unit in done for path in members(unit)} & group_dirs
    if not dry_run():
        remove_empty(ctx, emptied)
    others = sorted(group_dirs - emptied)
    empty = [path for path in others if not children(path, errors=ctx.errors)]
    reap(ctx, empty, idle=TRACKED, delete=remove_if_empty, keep=leftover_inside)
    if symlinks:
        log.info("kept every archive: the uv link mode is symlink")
    elif refs is not None:
        reap(ctx, [a for a in cache.archives() if a not in refs], age=UNTRACKED)


def remove_empty(ctx: Context, directories: set[Path]) -> None:
    for directory in sorted(directories):
        try:
            removed = remove_if_empty(directory)
        except Vanished:
            continue
        except OSError as error:
            ctx.fail(f"{directory}: {error}", directory)
            continue
        if removed is True:  # else a kept unit is still inside
            log.info(f"deleted {directory} (empty)")


def remove_if_empty(directory: Path) -> bool | str:
    """True, or why the directory stays. Raises `Vanished` when it is gone."""
    try:
        directory.rmdir()
    except FileNotFoundError as error:
        raise Vanished(error.errno, error.strerror, error.filename) from error
    except OSError as error:
        if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return "not empty"
        raise
    return True


def leftover_inside(directory: Path) -> str | None:
    """Why a directory without units stays: `children` does not list a leftover of housekeeping."""
    return "not empty" if os.listdir(directory) else None


if __name__ == "__main__":
    main()
