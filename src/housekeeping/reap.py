"""The loop every chore calls: decide, check use, delete, log."""

import errno
import os
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, NoReturn

import humanfriendly

from housekeeping import config as config_module
from housekeeping import log, platform, trash
from housekeeping.config import Config, ConfigError
from housekeeping.errors import Errors
from housekeeping.evidence import Inode, Seen, last_used, look
from housekeeping.inuse import InUseUnknown, in_use, used_paths
from housekeeping.mode import dry_run
from housekeeping.platform import InUse, try_lock
from housekeeping.state import State
from housekeeping.trash import Leftover, Vanished
from housekeeping.units import Unit, key, members


@dataclass
class Context:
    chore: str
    now: float
    config: Config
    state: State
    used: frozenset[str] | None  # None: the in-use check is unknown, so reap deletes nothing
    deleted: int = 0
    freed: int = 0
    would_delete: int = 0  # dry-run totals, kept apart from the real ones
    would_free: int = 0
    # Dry run: how many hard links of a file would be gone.
    would_unlink: Counter[Inode] = field(default_factory=Counter)
    errors: Errors = field(default_factory=lambda: Errors(announce=True))
    _lock: ExitStack = field(default_factory=ExitStack, repr=False, compare=False)

    @classmethod
    def start(cls, chore: str) -> "Context":
        """Take the chore lock for the life of the process. Exit 0 if another run holds it.

        Exit 1 before any change if the config or the home directory cannot be used.
        """
        dry = dry_run()
        try:
            config = config_module.load()
        except ConfigError as error:
            log.error(f"{chore}: {error}")
            raise SystemExit(1) from error
        state_dir = config_module.state_dir()
        if not dry:
            state_dir.mkdir(parents=True, exist_ok=True)
        lock = ExitStack()
        if not lock.enter_context(try_lock(state_dir / f"{chore}.lock", create=not dry)):
            lock.close()
            log.warning(f"{chore}: another run holds the lock, so this run stops")
            raise SystemExit(0)
        now = os.environ.get("HOUSEKEEPING_NOW")
        ctx = cls(
            chore=chore,
            now=float(now) if now else time.time(),
            config=config,
            state=State.load(state_dir / f"{chore}.json"),
            used=None,
            _lock=lock,
        )
        try:
            ctx.used = used_paths()
        except InUseUnknown as error:
            ctx.fail(f"{chore}: the in-use check is unknown, so nothing is deleted: {error}")
        return ctx

    def close(self) -> None:
        self._lock.close()

    def section(self) -> dict[str, Any]:
        return self.config.chore(self.chore)

    def fail(self, message: str, path: object = None) -> None:
        """Record and log an error. A path that already has one is not counted or logged again.

        Pass the path whose read or write failed (an OSError `filename`), when there is one.
        """
        self.errors.add(message, path)

    def check_roots(self, *roots: Path) -> bool:
        """False, with an error for each, when a root exists and is no directory or cannot be read.

        A missing root is fine: the chore has nothing to do there. Pass resolved roots.
        """
        ok = True
        for root in roots:
            try:
                is_dir = stat.S_ISDIR(os.stat(root).st_mode)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as error:
                self.fail(f"{self.chore}: {root}: {error}", root)
                ok = False
                continue
            if not is_dir:
                self.fail(f"{self.chore}: {root} is not a directory.", root)
                ok = False
        return ok

    def path(self, key: str, default: Path | None) -> Path | None:
        """A path key of the section. A bad value is an error and gives None."""
        value = self.section().get(key)
        if value is None:
            return default
        if not isinstance(value, str) or not Path(value).is_absolute():
            self.fail(f"{self.chore}: '{key}' must be an absolute path, not {value!r}.")
            return None
        return Path(value)

    def keys(self, allowed: Mapping[str, type]) -> None:
        """Warn about an unknown key. A key of the wrong type is an error."""
        for name, value in self.section().items():
            expected = allowed.get(name)
            if expected is None:
                log.warning(f"{self.chore}: unknown key '{name}' in the config")
            elif not _fits(value, expected):
                self.fail(f"{self.chore}: '{name}' must be {expected.__name__}, not {value!r}.")


def _fits(value: Any, expected: type) -> bool:
    if isinstance(value, bool):
        return expected is bool
    return isinstance(value, int | float) if expected is float else isinstance(value, expected)


def reap(
    ctx: Context,
    units: Iterable[Unit],
    *,
    idle: timedelta | None = None,
    age: timedelta | None = None,
    evidence: Callable[[Unit], float | None] | None = None,
    delete: Callable[[Unit], bool | str] | None = None,
    size: Callable[[Unit], int] | None = None,
    keep: Callable[[Unit], str | None] | None = None,
    log_units: bool = True,
    shows_use: Callable[[Unit], Iterable[Path]] = members,
) -> list[Unit]:
    """Delete the units that the rule selects. Return the deleted ones, or the would-be ones.

    Without `evidence`, the idle rule looks for use only in the members that `shows_use` returns.
    It must return at least one member of each unit.
    """
    units = list(dict.fromkeys(units))  # a unit listed twice counts once
    if (idle is None) == (age is None):
        raise ValueError("Give exactly one of idle and age.")
    if any(isinstance(unit, str) for unit in units) and (evidence is None or delete is None):
        raise ValueError("A str unit needs both evidence and delete.")
    if shows_use is not members and (evidence is not None or idle is None):
        raise ValueError("shows_use needs the idle rule without evidence.")
    shown: dict[Unit, tuple[Path, ...]] = {}
    if idle is not None and evidence is None:
        for unit in units:  # all before the first look, so a wrong filter changes nothing
            paths = tuple(shows_use(unit))
            if not paths or not set(paths) <= set(members(unit)):
                raise ValueError(
                    f"shows_use gave {paths} for {key(unit)}, not some of its members."
                )
            shown[unit] = paths
    reaper = _Reap(ctx, idle, age, evidence, delete, size, keep, log_units, shown)
    return reaper.run(units)


@dataclass
class _Reap:
    ctx: Context
    idle: timedelta | None
    age: timedelta | None
    evidence: Callable[[Unit], float | None] | None
    delete: Callable[[Unit], bool | str] | None
    size: Callable[[Unit], int] | None
    keep: Callable[[Unit], str | None] | None
    log_units: bool
    shown: Mapping[Unit, tuple[Path, ...]]  # the members whose looks are evidence, per unit

    def __post_init__(self) -> None:
        self.window = (self.idle if self.idle is not None else self.age).total_seconds()
        self.dry = dry_run()
        # A real run looks at the link counts again in each call of `reap`.
        self.unlinked: Counter[Inode] = self.ctx.would_unlink if self.dry else Counter()

    def tell(self, message: str) -> None:
        if self.log_units:
            log.info(message)

    def fail(self, unit: Unit, error: OSError) -> None:
        self.ctx.fail(f"{key(unit)}: {error}", error.filename)

    def run(self, units: list[Unit]) -> list[Unit]:
        picks: list[tuple[Unit, _Plan]] = []
        for unit in units:
            try:
                plan = self.decide(unit)
            except FileNotFoundError:
                log.debug(f"{key(unit)} vanished, so it is skipped")
            except OSError as error:
                self.fail(unit, error)
            else:
                if plan is not _KEEP:
                    picks.append((unit, plan))
        return self.apply(picks)

    def decide(self, unit: Unit) -> "_Plan | object":
        """Return _KEEP, or the plan for a unit that the rule deletes."""
        paths = members(unit)
        present = _present(paths)  # an error other than a missing path goes to run()
        if paths and not present:
            log.debug(f"{key(unit)} vanished, so it is skipped")
            return _KEEP
        if self.ctx.used is not None and self.busy(paths, self.ctx.used):
            self.mark_in_use(unit)
            return _KEEP
        if self.idle is not None:
            due, seen = self.idle_rule(unit, paths)
        else:
            due, seen = self.age_rule(unit, present), {}
        if not due:
            return _KEEP
        reason = self.keep(unit) if self.keep else None
        if reason:
            self.tell(f"kept {key(unit)}: {reason}")
            return _KEEP
        if self.size:
            return _Plan(self.size(unit), None)
        if not paths:
            return _Plan(None, None)
        parts = tuple(
            seen[p] if p in seen else look(p, now=self.ctx.now, reset=False) for p in paths
        )
        return _Plan(None, parts)

    def idle_rule(self, unit: Unit, paths: tuple[Path, ...]) -> tuple[bool, dict[Path, Seen]]:
        """Return whether the unit is due, and what its evidence looks saw of its members."""
        now = self.ctx.now
        seen: dict[Path, Seen] = {}
        if self.evidence:
            found = self.evidence(unit)
            if found is not None and found > now:
                found = None  # a future time is unknown
        else:
            seen = {path: look(path, now=now, reset=not self.dry) for path in self.shown[unit]}
            found, tracked = last_used(seen.values(), now=now)
            if not tracked:
                log.info(f"kept {key(unit)}: atime is not tracked on this file system")
                return False, {}
        before = self.ctx.state.last_used(unit, now)
        if before is None:
            last = now  # the first sighting counts as used now
        else:
            last = before if found is None else max(found, before)
        self.ctx.state.record(unit, last)
        return now - last > self.window, seen

    def age_rule(self, unit: Unit, present: tuple[Path, ...]) -> bool:
        now = self.ctx.now
        stamp = self.evidence(unit) if self.evidence else platform.lstat(present[0]).st_mtime
        if stamp is not None and stamp > now:
            stamp = None  # a future time is unknown
        if stamp is None:
            stamp = self.ctx.state.last_used(unit, now)
            if stamp is None:
                stamp = now  # the first sighting starts the age
            self.ctx.state.record(unit, stamp)
        return self.ctx.now - stamp > self.window

    def busy(self, paths: tuple[Path, ...], snapshot: frozenset[str]) -> bool:
        return any(in_use(path, snapshot) for path in paths)

    def loaded(self, paths: tuple[Path, ...]) -> bool:
        """Ask before any change: a chore's own `delete` changes things before it calls
        `trash.remove`.
        """
        try:
            return any(platform.holds_loaded_file(path) for path in paths)
        except InUse:
            return True

    def mark_in_use(self, unit: Unit) -> None:
        """Being in use is a use now for idle mode. It keeps the age for age mode."""
        state = self.ctx.state
        if self.idle is not None:
            state.record(unit, self.ctx.now)
        elif (before := state.last_used(unit, self.ctx.now)) is not None:
            state.record(unit, before)
        self.tell(f"kept {key(unit)}: in use")

    def apply(self, picks: "list[tuple[Unit, _Plan]]") -> list[Unit]:
        done: list[Unit] = []
        freed = 0
        snapshot = self.fresh_snapshot() if picks else frozenset()
        if snapshot is None:
            for unit, _ in picks:
                self.tell(f"kept {key(unit)}: in-use check unknown")
            picks = []
        for unit, plan in picks:
            try:
                used = self.busy(members(unit), snapshot) or self.loaded(members(unit))
            except OSError as error:
                self.fail(unit, error)
                continue
            if used:
                self.mark_in_use(unit)
            else:
                counted, actual = self.remove(unit, plan)
                if counted:
                    done.append(unit)
                    freed += actual or 0
        if self.dry:
            self.ctx.would_delete += len(done)
            self.ctx.would_free += freed
        else:
            self.ctx.freed += freed
        if not self.log_units:
            verb = "would delete" if self.dry else "deleted"
            log.info(f"{verb} {len(done)} units ({humanfriendly.format_size(freed, binary=True)})")
        return done

    def fresh_snapshot(self) -> frozenset[str] | None:
        """One snapshot per call, taken after the decisions and before the first delete.

        None means the check is unknown. A start failure was already reported.
        """
        if self.ctx.used is None:
            return None
        try:
            return used_paths()
        except InUseUnknown as error:
            self.ctx.fail(
                f"{self.ctx.chore}: the in-use check is unknown, so nothing is deleted: {error}"
            )
            return None

    def remove(self, unit: Unit, plan: "_Plan") -> tuple[bool, int | None]:
        """Delete the unit. Return whether it counts as deleted, and the size that it freed."""
        name = key(unit)
        if self.dry:
            size = self.freed(plan)
            self.tell(f"would delete {_named(name, size)}")
            return True, size
        removed: tuple[int, ...] | None = None  # None: the unit counts as whole
        try:
            if self.delete:
                result = self.delete(unit)
            else:
                removed = trash.remove(unit, self.ctx.config).removed
                result = True
        except InUse:
            self.mark_in_use(unit)
            return False, None
        except Vanished:
            log.debug(f"{name} vanished, so it is skipped")
            return False, None
        except Leftover as error:  # members left their paths; purge finishes the rest
            for each in (error, error.refusal, *error.others):
                if each is not None:
                    self.fail(unit, each)
            removed, result = error.removed, True
        except OSError as error:
            self.fail(unit, error)
            return False, None
        if result is not True:
            self.tell(f"kept {name}: {result or 'not deleted'}")
            return False, None
        partial = removed is not None and len(removed) < len(members(unit))
        size = self.freed(plan, removed if partial else None)
        self.ctx.deleted += 1
        self.tell(f"deleted {_named(name, size, partial=partial)}")
        return True, size

    def freed(self, plan: "_Plan", removed: tuple[int, ...] | None = None) -> int | None:
        """The bytes that the unit freed, or its members `removed`. None when that is not known.

        A file with more hard links counts with the last one, so call this once for each removal.
        """
        if plan.parts is None:
            return plan.size if removed is None else None
        parts = plan.parts if removed is None else [plan.parts[i] for i in removed]
        total = 0
        for seen in parts:
            total += seen.size
            for inode, file in seen.linked.items():
                self.unlinked[inode] += file.met
                if self.unlinked[inode] >= file.links:
                    total += file.size
        return total


def _present(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """The members that exist. Only a missing path counts as absent."""
    found = []
    for path in paths:
        try:
            platform.lstat(path)
        except FileNotFoundError:
            continue
        found.append(path)
    return tuple(found)


def _named(name: str, size: int | None, *, partial: bool = False) -> str:
    if size is None:
        return f"{name} (partial)" if partial else name
    return f"{name} ({humanfriendly.format_size(size, binary=True)})"


@dataclass
class _Plan:
    """What `decide` found: the size that the chore gave, or a look at each member."""

    size: int | None
    parts: tuple[Seen, ...] | None


_KEEP = object()


def remove_empty(ctx: Context, directories: Iterable[Path], *, log_units: bool = True) -> None:
    """Remove each directory that is empty."""
    for directory in sorted(directories):
        try:
            removed = remove_if_empty(directory)
        except Vanished:
            continue
        except InUse:
            if log_units:
                log.info(f"kept {directory}: in use")
            continue
        except OSError as error:
            ctx.fail(f"{directory}: {error}", directory)
            continue
        if removed is True and log_units:  # else something is still inside
            log.info(f"deleted {directory} (empty)")


def remove_if_empty(directory: Path) -> bool | str:
    """True, or why the directory stays. Raises `Vanished` when it is gone, and `InUse`."""
    try:
        with platform.open_dir(directory.parent, grantable=False) as parent:
            parent.rmdir(directory.name)
    except FileNotFoundError as error:
        raise Vanished(error.errno, error.strerror, error.filename) from error
    except OSError as error:
        if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
            return "not empty"
        error.filename = str(directory)  # POSIX gives only the name
        raise
    return True


def finish(ctx: Context) -> NoReturn:
    """Save the state, log the totals and exit 1 if any error happened."""
    try:
        ctx.state.save()
    except OSError as error:
        ctx.fail(f"{ctx.chore}: the state cannot be saved: {error}")
    ctx.close()
    planned = dry_run()
    amount = humanfriendly.format_size(ctx.would_free if planned else ctx.freed, binary=True)
    count = ctx.would_delete if planned else ctx.deleted
    verb = "would free" if planned else "freed"
    log.info(f"{verb} {amount} in {count} units, {len(ctx.errors)} errors")
    sys.exit(1 if ctx.errors else 0)
