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
MIN_UV evidence: 0.12.23 waits for a held cache `.lock` in venv, pip install and run (tested).
"""

import errno
import fnmatch
import os
import re
import stat
import tomllib
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from housekeeping import TRACKED, UNTRACKED, log
from housekeeping.evidence import Seen, last_used, look
from housekeeping.files import read_foreign
from housekeeping.inuse import canonical
from housekeeping.locks import try_lock
from housekeeping.mode import dry_run
from housekeeping.reap import Context, finish, reap
from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool
from housekeeping.units import Group, Unit, at_depth, children, members, resolve_root

MIN_UV = (0, 12, 23)
_VERSION = re.compile(r"uv (\d+)\.(\d+)\.(\d+)(?: \(.*\))?")
_FILES = {".lock", ".gitignore", "CACHEDIR.TAG"}
_ENTRY_BUCKETS = ("builds-v*", "interpreter-v*", "python-v*", "binaries-v*", "osv-v*")
_POINTER_BUCKETS = ("wheels-v*", "sdists-v*")  # their entries hold symlinks to archives
_DEPTH_BUCKETS = ("simple-v*", "flat-index-v*")
_REFERENCING = ("environments-v*", *_POINTER_BUCKETS)  # buckets that hold archive symlinks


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
    with try_lock(root / ".lock", "flock", create=not dry_run()) as free:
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

    uv skips a user file that it has no permission to read, so the chore skips it too.
    """
    if user and not os.access(path, os.R_OK):
        return False  # uv skips a user file that it may not read; `read_foreign` would warn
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


def _system_sets_symlink() -> bool:
    """uv reads the first regular `<XDG_CONFIG_DIRS entry>/uv/uv.toml`, else `/etc/uv/uv.toml`.

    `os.path.isfile` tests an entry file as uv does: it follows a symlink, and a stat error means
    no file. At `/etc/uv`, a file that is not regular gives no symlink mode in uv either.

    A relative entry before that file counts as symlink mode: uv resolves it against its
    working directory, which the chore cannot know. An empty entry is skipped, as uv skips it.
    """
    for entry in (os.environ.get("XDG_CONFIG_DIRS") or DEFAULT_XDG_CONFIG_DIRS).split(":"):
        if not entry:
            continue
        if not os.path.isabs(entry):
            log.warning(
                f"XDG_CONFIG_DIRS has the relative entry {entry!r}, so the chore assumes"
                " the symlink link mode"
            )
            return True
        path = Path(entry) / "uv" / "uv.toml"
        if os.path.isfile(path):
            return _sets_symlink(path)
    path = SYSTEM_CONFIG_DIR / "uv" / "uv.toml"
    return os.path.isfile(path) and _sets_symlink(path)


def symlink_link_mode() -> bool:
    """True when venvs outside the cache can link into the archives.

    The chore reads the files in the order that uv reads them: `UV_CONFIG_FILE` alone, or the
    user file and then the system file. A file that uv reads but the chore cannot read counts
    as symlink mode. A project file and `--link-mode` are not seen.
    """
    if os.environ.get("UV_LINK_MODE") == "symlink":
        return True
    if explicit := os.environ.get("UV_CONFIG_FILE"):
        if os.path.isabs(explicit):
            return _sets_symlink(Path(explicit))
        log.warning(
            f"UV_CONFIG_FILE is the relative path {explicit!r}, so the chore assumes"
            " the symlink link mode"
        )
        return True
    home = os.environ.get("XDG_CONFIG_HOME")
    user = Path(home) if home and os.path.isabs(home) else Path.home() / ".config"  # XDG spec
    return _sets_symlink(user / "uv" / "uv.toml", user=True) or _system_sets_symlink()


class _Doubt(Exception):
    """The walk cannot be sure that it saw every reference."""


class Cache:
    """The layout of one uv cache and the symlinks that point into its archives."""

    def __init__(self, ctx: Context, root: Path) -> None:
        self.ctx = ctx
        self.root = root
        self.real_root = Path(canonical(os.path.realpath(root)))
        self.dirs: dict[str, list[Path]] = defaultdict(list)  # bucket pattern -> directories
        self.tmp: list[Path] = []
        self.doubts: list[str] = []
        self._archives: list[Path] | None = None

    def scan_root(self) -> None:
        patterns = ("environments-v*", "archive-v*", "git-v*", *_ENTRY_BUCKETS)
        patterns += (*_POINTER_BUCKETS, *_DEPTH_BUCKETS)
        failed: list[str] = []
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
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                continue
            except OSError as error:
                self.ctx.fail(f"{path}: {error}")
                if pattern in _REFERENCING:
                    self.doubts.append(f"{path} cannot be read")
                continue
            if stat.S_ISDIR(mode):
                self.dirs[pattern].append(path)
            elif pattern in _REFERENCING:
                self.doubts.append(f"{path} is not a directory")
            elif stat.S_ISLNK(mode):
                log.warning(f"{path} is a symlink, so the chore skips it")
            else:
                log.info(f"unknown uv cache entry {name}")

    def archives(self) -> list[Path]:
        """The real directories in the `archive-v*` buckets. The buckets are listed once per run."""
        if self._archives is None:
            self._archives = [
                archive
                for bucket in self.dirs["archive-v*"]
                for archive in children(bucket, dirs_only=True, errors=self.ctx.errors)
            ]
        return self._archives

    def archive_of(self, link: Path) -> Path | None:
        """The archive that the symlink points into. The link itself is never followed.

        The directory part of the target resolves by real paths, as the kernel does it.
        """
        try:
            target = os.readlink(link)
        except OSError as error:
            if error.errno == errno.EINVAL:  # not a symlink
                return None
            raise
        full = os.path.join(link.parent, target.rstrip("/") or "/")
        directory, name = os.path.split(full)
        resolved = Path(os.path.realpath(directory), name)
        if ".." not in resolved.parts:
            resolved = Path(canonical(str(resolved)))  # the on-disk case, as in `real_root`
        try:
            parts = resolved.relative_to(self.real_root).parts
        except ValueError:
            return None
        if len(parts) < 2 or not fnmatch.fnmatchcase(parts[0], "archive-v*") or ".." in parts:
            return None
        return self.root / parts[0] / parts[1]

    def symlinks_in(self, top: Path) -> list[Path]:
        """Every symlink below top. A directory error is raised, so no reference is missed."""

        def fail(error: OSError) -> None:
            raise error

        found = []
        for where, dirs, files in os.walk(top, followlinks=False, onerror=fail):
            found += [Path(where, n) for n in (*dirs, *files) if os.path.islink(Path(where, n))]
        return found

    def collect(self, top: Path, refs: dict[Path, list[Path]]) -> None:
        """Add the references below top. A symlink that is no archive reference is a doubt."""
        with os.scandir(top) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                archive = self.archive_of(path)
                if archive is None:
                    raise _Doubt(f"{path} is a symlink that points outside the archives")
                refs[archive].append(path)
            elif entry.is_dir(follow_symlinks=False):
                self.collect(path, refs)

    def check_names(self, refs: dict[Path, list[Path]]) -> None:
        """A link may name an archive that the file system finds under another spelling."""
        listed = set(self.archives())
        for archive in refs:
            if archive not in listed and os.path.lexists(archive):
                raise _Doubt(f"{archive} exists, but no archive directory has exactly that name")

    def references(self) -> dict[Path, list[Path]] | None:
        """Archive -> the symlinks that point to it. None if any doubt remains."""
        refs: dict[Path, list[Path]] = defaultdict(list)
        try:
            if self.doubts:
                raise _Doubt(self.doubts[0])
            for pattern in _REFERENCING:
                for bucket in self.dirs[pattern]:
                    self.collect(bucket, refs)
            self.check_names(refs)
        except _Doubt as doubt:
            log.warning(f"uv: the archive references are unknown, so no archive goes: {doubt}")
            return None
        except OSError as error:
            self.ctx.fail(f"uv: the archive references are unknown, so no archive goes: {error}")
            return None
        return refs

    def environment_units(
        self, refs: dict[Path, list[Path]] | None, symlinks: bool
    ) -> tuple[list[Unit], list[Unit], set[Path]]:
        """Return venvs and env groups, the link-only units, and the group directories."""
        plain: list[Unit] = []
        linked: list[Unit] = []
        group_dirs: set[Path] = set()
        for bucket in self.dirs["environments-v*"]:
            for entry in children(bucket, dirs_only=True, errors=self.ctx.errors):
                if os.path.lexists(entry / "pyvenv.cfg"):
                    plain.append(entry)
                    continue
                group_dirs.add(entry)
                if symlinks or refs is None:
                    continue  # an archive may have a user that the walk cannot see
                for link in children(entry, errors=self.ctx.errors):
                    try:
                        archive = self.archive_of(link)
                    except OSError as error:
                        self.ctx.fail(f"{link}: {error}")
                        continue
                    if archive is None:
                        continue
                    if refs.get(archive) == [link]:
                        plain.append(Group((link, archive)))
                    else:
                        linked.append(link)
        return plain, linked, group_dirs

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

    def linked_evidence(self) -> Callable[[Unit], float | None]:
        """Evidence for a unit that points into archives: its own times and the archives' times.

        A use of the unit shows as a read of its archive, not of the symlink. The archive is
        looked at once per run, because a look re-arms the atime.
        """
        seen: dict[Path, Seen] = {}

        def archive_look(archive: Path) -> Seen:
            if archive not in seen:
                seen[archive] = look(archive, now=self.ctx.now, reset=not dry_run())
            return seen[archive]

        def evidence(unit: Unit) -> float | None:
            (path,) = members(unit)
            links = [path] if path.is_symlink() else self.symlinks_in(path)
            archives = dict.fromkeys(a for link in links if (a := self.archive_of(link)))
            looks = [look(path, now=self.ctx.now, reset=not dry_run())]
            looks += [archive_look(archive) for archive in archives]
            found, tracked = last_used(looks, now=self.ctx.now)
            if not tracked:
                log.info(f"kept {path}: atime is not tracked on this file system")
                return self.ctx.now
            return found

        return evidence


def clean(ctx: Context, root: Path) -> None:
    symlinks = symlink_link_mode()
    cache = Cache(ctx, root)
    cache.scan_root()
    refs = cache.references()
    plain, linked, group_dirs = cache.idle_units(refs, symlinks)
    done = reap(ctx, plain, idle=TRACKED)
    done += reap(ctx, linked, idle=TRACKED, evidence=cache.linked_evidence())
    if not dry_run():
        remove_empty(ctx, {members(unit)[0].parent for unit in done} & group_dirs)
    if symlinks:
        log.info("kept every archive: the uv link mode is symlink")
    elif refs is not None:
        reap(ctx, [a for a in cache.archives() if a not in refs], age=UNTRACKED)


def remove_empty(ctx: Context, directories: set[Path]) -> None:
    for directory in sorted(directories):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):  # a kept unit is still inside
                ctx.fail(f"{directory}: {error}")
            continue
        log.info(f"deleted {directory} (empty)")


if __name__ == "__main__":
    main()
