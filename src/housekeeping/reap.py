"""The loop every chore calls: decide, check use, delete, log."""

import os
import stat
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, NoReturn

import humanfriendly

from housekeeping import config as config_module
from housekeeping import log, platform, trash
from housekeeping.config import Config
from housekeeping.errors import Errors
from housekeeping.evidence import last_used, look
from housekeeping.inuse import InUseUnknown, in_use, used_paths
from housekeeping.mode import dry_run
from housekeeping.platform import try_lock
from housekeeping.state import State
from housekeeping.trash import Leftover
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
    errors: Errors = field(default_factory=lambda: Errors(announce=True))
    _lock: ExitStack = field(default_factory=ExitStack, repr=False, compare=False)

    @classmethod
    def start(cls, chore: str) -> "Context":
        """Take the chore lock for the life of the process. Exit 0 if another run holds it."""
        dry = dry_run()
        config = config_module.load()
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
        if not isinstance(value, str) or not value or not os.path.isabs(value):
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
            due, sizes = self.idle_rule(unit, paths)
        else:
            due, sizes = self.age_rule(unit, present), {}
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
            sizes[p] if p in sizes else look(p, now=self.ctx.now, reset=False).size for p in paths
        )
        return _Plan(sum(parts), parts)

    def idle_rule(self, unit: Unit, paths: tuple[Path, ...]) -> tuple[bool, dict[Path, int]]:
        """Return whether the unit is due, and the member sizes that its evidence look measured."""
        now = self.ctx.now
        sizes: dict[Path, int] = {}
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
            sizes = {path: result.size for path, result in seen.items()}
        before = self.ctx.state.last_used(unit, now)
        if before is None:
            last = now  # the first sighting counts as used now
        else:
            last = before if found is None else max(found, before)
        self.ctx.state.record(unit, last)
        return now - last > self.window, sizes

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
            if self.busy(members(unit), snapshot):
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
        name, size = key(unit), plan.size
        if self.dry:
            self.tell(f"would delete {_named(name, size)}")
            return True, size
        try:
            result = self.delete(unit) if self.delete else self.trash_all(unit, plan)
        except _Vanished:
            log.debug(f"{name} vanished, so it is skipped")
            return False, None
        except Leftover as error:
            self.fail(unit, error)  # the unit is gone from its path; purge finishes the rest
            result = True
        except OSError as error:
            self.fail(unit, error)
            return False, None
        if isinstance(result, _Partial):
            self.ctx.deleted += 1
            self.tell(f"deleted {_named(name, result.size, partial=True)}")
            return True, result.size
        if result is True:
            self.ctx.deleted += 1
            self.tell(f"deleted {_named(name, size)}")
            return True, size
        self.tell(f"kept {name}: {result or 'not deleted'}")
        return False, None

    def trash_all(self, unit: Unit, plan: "_Plan") -> "bool | _Partial":
        """Remove each member in order, after a mount check of all of them.

        The unit counts as deleted once a member is gone. Every error is reported.
        A member that vanished or failed makes the result partial, with the removed size
        if the plan has member sizes.
        """
        paths = members(unit)
        for path in paths:
            trash.check_mounts(path)
        errors: list[OSError] = []
        removed: list[int] = []
        partial = False
        for index, path in enumerate(paths):
            try:
                platform.lstat(path)
            except FileNotFoundError:
                partial = True
                continue
            except OSError as error:
                errors.append(error)
                partial = True
                continue
            try:
                trash.remove(path, self.ctx.config)
            except Leftover as error:  # the member left its path; purge finishes the rest
                errors.append(error)
            except OSError as error:
                errors.append(error)
                partial = True
                continue
            removed.append(index)
        if not removed:
            if not errors:
                raise _Vanished
            for error in errors[1:]:
                self.fail(unit, error)
            raise errors[0]
        for error in errors:
            self.fail(unit, error)
        if not partial:
            return True
        parts = plan.parts
        return _Partial(None if parts is None else sum(parts[i] for i in removed))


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


class _Vanished(Exception):
    """No member of the unit existed when its delete began."""


@dataclass
class _Partial:
    """Some members are removed and some are not. `size` is what the removed ones freed, if known."""

    size: int | None


@dataclass
class _Plan:
    """What `decide` found: the unit size, and one size per member when it is known."""

    size: int | None
    parts: tuple[int, ...] | None


_KEEP = object()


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
