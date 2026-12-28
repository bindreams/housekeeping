import errno
import os
import re
import shutil
import subprocess
import sys
from datetime import timedelta

import pytest
from conftest import deny_unlink, refuse

from housekeeping import RESCUE, TRACKED, UNTRACKED, evidence, inuse, platform, trash
from housekeeping import config as config_module
from housekeeping import reap as reap_module
from housekeeping.evidence import Seen
from housekeeping.inuse import InUseUnknown
from housekeeping.platform import InUse
from housekeeping.reap import Context, dry_run, finish, reap
from housekeeping.trash import MountInUnit
from housekeeping.units import Group, children, members

NOW = 1_700_000_000.0
DAY = 86400.0


@pytest.fixture(autouse=True)
def used(monkeypatch):
    """The in-use snapshot. A test changes `paths`, or sets an exception to raise."""
    box = {"paths": frozenset(), "calls": 0}

    def fake():
        box["calls"] += 1
        if isinstance(box["paths"], Exception):
            raise box["paths"]
        return box["paths"]

    monkeypatch.setattr(reap_module, "used_paths", fake)
    return box


@pytest.fixture
def begin(monkeypatch, request):
    def start(now, chore="demo"):
        monkeypatch.setenv("HOUSEKEEPING_NOW", str(now))
        ctx = Context.start(chore)
        request.addfinalizer(ctx.close)
        return ctx

    return start


@pytest.fixture
def cycle(begin):
    """One whole run: start, reap, save, release the lock."""

    def run(now, units, **options):
        if "age" not in options:
            options.setdefault("idle", TRACKED)
        ctx = begin(now)
        result = reap(ctx, units, **options)
        ctx.state.save()
        ctx.close()
        return ctx, result

    return run


def make_unit(root, name="u1"):
    unit = root / "cache" / name
    unit.mkdir(parents=True)
    (unit / "data").write_text("x")
    return unit


def busy(*units):
    return frozenset(platform.canonical(str(unit)) for unit in units)


def seen(last_used=None, *, tracked=True, unresettable=False):
    return lambda path, *, now, reset: Seen(last_used, 0, tracked, unresettable)


# Idle mode =====


def test_idle_unit_deleted_after_first_sighting(tmp_path, cycle):
    unit = make_unit(tmp_path)
    _, result = cycle(NOW, [unit])
    assert result == [] and unit.exists()
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [unit] and not unit.exists()
    assert ctx.deleted == 1 and ctx.errors == []


def test_recent_unit_kept(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 1 * DAY, [unit])
    assert result == [] and unit.exists() and ctx.deleted == 0


def test_in_use_unit_kept_and_recorded(tmp_path, cycle, used, begin):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    used["paths"] = busy(unit)
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [] and unit.exists()
    assert ctx.state.last_used(unit) == NOW + 3 * DAY


def test_group_deleted_together(tmp_path, cycle):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    cycle(NOW, [group])
    _, result = cycle(NOW + 3 * DAY, [group])
    assert result == [group] and not first.exists() and not second.exists()


def test_group_kept_when_any_member_in_use(tmp_path, cycle, used):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    cycle(NOW, [group])
    used["paths"] = busy(second)
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [] and first.exists() and second.exists()
    assert ctx.state.last_used(group) == NOW + 3 * DAY


def test_group_takes_evidence_only_from_the_members_that_show_use(tmp_path, cycle):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    measured = sum(reap_module.look(p, now=NOW, reset=False).size for p in (first, second))
    cycle(NOW, [group], shows_use=lambda unit: (first,))
    os.utime(second / "data", (NOW + 2 * DAY, NOW + 2 * DAY))
    ctx, result = cycle(NOW + 3 * DAY, [group], shows_use=lambda unit: (first,))
    assert result == [group] and not first.exists() and not second.exists()
    assert ctx.freed == measured


@pytest.mark.parametrize("window", [TRACKED, UNTRACKED, RESCUE])
def test_boundaries_exactly_2_14_90_days_kept(tmp_path, cycle, window):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit], idle=window)
    _, result = cycle(NOW + window.total_seconds(), [unit], idle=window)
    assert result == [] and unit.exists()
    _, result = cycle(NOW + window.total_seconds() + 1, [unit], idle=window)
    assert result == [unit]


def test_idle_none_evidence_is_first_sighting_or_state(tmp_path, cycle):
    unit = make_unit(tmp_path)
    ctx, _ = cycle(NOW, [unit], evidence=lambda unit: None)
    assert ctx.state.last_used(unit) == NOW
    ctx, result = cycle(NOW + 1 * DAY, [unit], evidence=lambda unit: None)
    assert ctx.state.last_used(unit) == NOW and result == []
    _, result = cycle(NOW + 3 * DAY, [unit], evidence=lambda unit: None)
    assert result == [unit]


def test_evidence_newer_than_state_wins(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit], evidence=lambda unit: NOW + 2.5 * DAY)
    assert result == [] and ctx.state.last_used(unit) == NOW + 2.5 * DAY


def test_future_state_time_is_clamped_to_now(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW + 100 * DAY, [unit])  # one run with a wrong clock records a future time
    ctx, result = cycle(NOW, [unit])
    assert result == [] and ctx.state.last_used(unit) == NOW
    _, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [unit] and not unit.exists()


def test_future_evidence_counts_as_unknown(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit], evidence=lambda unit: NOW + 100 * DAY)
    ctx, result = cycle(NOW + 3 * DAY, [unit], evidence=lambda unit: NOW + 100 * DAY)
    assert result == [unit] and ctx.state.last_used(unit) == NOW


def test_unresettable_unit_counts_as_used_now(tmp_path, cycle, monkeypatch):
    unit = make_unit(tmp_path)
    monkeypatch.setattr(reap_module, "look", seen(None, unresettable=True))
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [] and unit.exists()
    assert ctx.state.last_used(unit) == NOW + 3 * DAY


def test_noatime_skips_idle_rule(tmp_path, cycle, monkeypatch, capsys):
    unit = make_unit(tmp_path)
    monkeypatch.setattr(reap_module, "look", seen(None, tracked=False))
    cycle(NOW, [unit])
    _, result = cycle(NOW + 30 * DAY, [unit])
    assert result == [] and unit.exists()
    assert capsys.readouterr().err.count("not tracked") == 2
    # an evidence callback replaces the atime rule, so the rule applies again
    cycle(NOW, [unit], evidence=lambda unit: None)
    _, result = cycle(NOW + 3 * DAY, [unit], evidence=lambda unit: None)
    assert result == [unit]


def test_evidence_callback_skips_look_and_reset(tmp_path, cycle, monkeypatch):
    unit = make_unit(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("look must not run")

    monkeypatch.setattr(reap_module, "look", forbidden)
    options = {"evidence": lambda unit: NOW, "size": lambda unit: 1}
    cycle(NOW, [unit], **options)
    _, result = cycle(NOW + 3 * DAY, [unit], **options)
    assert result == [unit]


def test_fresh_snapshot_before_delete(tmp_path, cycle, used, begin):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx = begin(NOW + 3 * DAY)  # the start snapshot shows the unit as free
    used["paths"] = busy(unit)  # the unit is opened after that
    assert reap(ctx, [unit], idle=TRACKED) == []
    assert unit.exists() and ctx.state.last_used(unit) == NOW + 3 * DAY


# Age mode =====


def test_age_mode(tmp_path, cycle):
    unit = make_unit(tmp_path)
    os.utime(unit, (NOW - 3 * DAY, NOW - 3 * DAY))
    _, result = cycle(NOW, [unit], age=TRACKED)
    assert result == [unit] and not unit.exists()
    fresh = make_unit(tmp_path, "u2")
    os.utime(fresh, (NOW - 1 * DAY, NOW - 1 * DAY))
    _, result = cycle(NOW, [fresh], age=TRACKED)
    assert result == [] and fresh.exists()
    _, result = cycle(NOW, [fresh], age=TRACKED, evidence=lambda unit: NOW - 3 * DAY)
    assert result == [fresh]


def test_age_mode_state_time_survives_three_runs(tmp_path, cycle):
    unit = make_unit(tmp_path)
    for offset in (0, 1 * DAY, 2 * DAY):
        _, result = cycle(NOW + offset, [unit], age=TRACKED, evidence=lambda unit: None)
        assert result == []
    ctx, result = cycle(NOW + 3 * DAY, [unit], age=TRACKED, evidence=lambda unit: None)
    assert result == [unit]
    assert ctx.state.last_used(unit) == NOW


def test_age_mode_future_state_time_is_clamped_to_now(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW + 100 * DAY, [unit], age=TRACKED, evidence=lambda unit: None)
    ctx, result = cycle(NOW, [unit], age=TRACKED, evidence=lambda unit: None)
    assert result == [] and ctx.state.last_used(unit) == NOW
    _, result = cycle(NOW + 3 * DAY, [unit], age=TRACKED, evidence=lambda unit: None)
    assert result == [unit]


def test_age_mode_future_unit_mtime_counts_as_unknown(tmp_path, cycle):
    unit = make_unit(tmp_path)
    os.utime(unit, (NOW + 10 * DAY, NOW + 10 * DAY))
    ctx, result = cycle(NOW, [unit], age=TRACKED)
    assert result == [] and ctx.state.last_used(unit) == NOW  # first sighting starts the age
    _, result = cycle(NOW + 3 * DAY, [unit], age=TRACKED)
    assert result == [unit] and not unit.exists()


def test_age_mode_in_use_does_not_reset_age(tmp_path, cycle, used):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit], age=TRACKED, evidence=lambda unit: None)
    used["paths"] = busy(unit)
    ctx, result = cycle(NOW + 1 * DAY, [unit], age=TRACKED, evidence=lambda unit: None)
    assert result == [] and ctx.state.last_used(unit) == NOW
    used["paths"] = frozenset()
    _, result = cycle(NOW + 3 * DAY, [unit], age=TRACKED, evidence=lambda unit: None)
    assert result == [unit]


# Deletion and errors =====


def test_custom_delete_reason_logged_and_not_counted(tmp_path, cycle, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit], delete=lambda unit: "tool is busy")
    assert result == [] and ctx.deleted == 0 and unit.exists()
    assert f"kept {unit}: tool is busy" in capsys.readouterr().err


def test_custom_delete_true_counts(tmp_path, cycle, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit], delete=lambda unit: True)
    assert result == [unit] and ctx.deleted == 1
    assert f"deleted {unit}" in capsys.readouterr().err


def test_preconditions_raise(tmp_path, begin):
    unit = make_unit(tmp_path)
    ctx = begin(NOW)
    with pytest.raises(ValueError):
        reap(ctx, [unit])
    with pytest.raises(ValueError):
        reap(ctx, [unit], idle=TRACKED, age=TRACKED)
    with pytest.raises(ValueError):
        reap(ctx, ["key"], idle=TRACKED)
    with pytest.raises(ValueError):
        reap(ctx, ["key"], idle=TRACKED, evidence=lambda unit: None)
    with pytest.raises(ValueError):
        reap(ctx, ["key"], age=TRACKED, delete=lambda unit: True)
    with pytest.raises(ValueError):
        reap(ctx, [unit], idle=TRACKED, evidence=lambda unit: None, shows_use=lambda unit: ())
    with pytest.raises(ValueError):
        reap(ctx, [unit], age=TRACKED, shows_use=lambda unit: ())


@pytest.mark.parametrize(
    "wrong",
    [lambda unit: (), lambda unit: iter(()), lambda unit: (unit.parent / "stranger",)],
    ids=["empty", "empty generator", "not a member"],
)
def test_a_wrong_shows_use_raises_before_any_unit_is_looked_at(tmp_path, begin, wrong):
    earlier, unit = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    data = earlier / "data"
    os.utime(data, ns=(data.stat().st_mtime_ns,) * 2)  # a look with reset would lower the atime
    ctx = begin(NOW)

    def shows_use(u):
        return wrong(u) if u == unit else members(u)

    with pytest.raises(ValueError, match=re.escape(str(unit))):
        reap(ctx, [earlier, unit], idle=TRACKED, shows_use=shows_use)
    assert earlier.exists() and unit.exists()
    assert data.stat().st_atime_ns == data.stat().st_mtime_ns
    assert ctx.state.last_used(earlier) is None


def test_opaque_unit_needs_callbacks(tmp_path, cycle, monkeypatch, used, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("an opaque unit gets no look and no in-use check")

    monkeypatch.setattr(reap_module, "look", forbidden)
    monkeypatch.setattr(reap_module, "in_use", forbidden)
    deleted = []
    options = {
        "evidence": lambda unit: NOW - 3 * DAY,
        "delete": lambda unit: deleted.append(unit) or True,
        "age": TRACKED,
    }
    ctx, result = cycle(NOW, ["db-row-1"], **options)
    assert result == ["db-row-1"] and deleted == ["db-row-1"] and ctx.deleted == 1
    assert "deleted db-row-1\n" in capsys.readouterr().err
    cycle(NOW, ["db-row-2"], size=lambda unit: 2048, **options)
    assert "deleted db-row-2 (2 KiB)" in capsys.readouterr().err


def test_size_callback_and_summary_line(tmp_path, cycle, capsys):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    cycle(NOW, [first, second])
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [first, second], size=lambda unit: 1024)
    err = capsys.readouterr().err
    assert f"deleted {first} (1 KiB)" in err and ctx.freed == 2048
    third, fourth = make_unit(tmp_path, "c"), make_unit(tmp_path, "d")
    cycle(NOW, [third, fourth])
    capsys.readouterr()
    _, result = cycle(NOW + 3 * DAY, [third, fourth], size=lambda unit: 1024, log_units=False)
    lines = capsys.readouterr().err.splitlines()
    assert len(result) == 2 and len(lines) == 1
    assert "2 units" in lines[0] and "2 KiB" in lines[0]


def test_vanished_unit_is_not_an_error(tmp_path, cycle, capsys):
    gone = tmp_path / "cache" / "gone"
    ctx, result = cycle(NOW, [gone], age=TRACKED)
    assert result == [] and ctx.errors == []
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])

    def vanish(unit):
        raise FileNotFoundError(unit)

    ctx, result = cycle(NOW + 3 * DAY, [unit], size=vanish)
    assert result == [] and ctx.errors == [] and unit.exists()
    assert "ERROR" not in capsys.readouterr().err


@pytest.mark.parametrize("dry", [False, True])
def test_vanished_idle_unit_is_skipped(tmp_path, cycle, monkeypatch, capsys, dry):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    shutil.rmtree(unit)
    if dry:
        monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    err = capsys.readouterr().err
    assert result == [] and ctx.errors == [] and ctx.deleted == 0
    assert "deleted" not in err and "would delete" not in err


def test_leftover_counts_as_deleted_with_error(tmp_path, cycle, monkeypatch):
    unit = make_unit(tmp_path)
    size = reap_module.look(unit, now=NOW, reset=False).size
    deny_unlink(monkeypatch, tmp_path, "data")  # so each moved unit leaves a rest in the trash
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [unit] and not unit.exists()
    assert ctx.deleted == 1 and ctx.freed == size and len(ctx.errors) == 1


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("grouped", [False, True])
def test_a_file_with_more_links_frees_its_size_once_and_with_the_last_link(
    tmp_path, cycle, monkeypatch, dry, grouped
):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    (first / "both").write_text("x" * 100)
    os.link(first / "both", second / "both")
    (first / "elsewhere").write_text("x" * 1000)
    os.link(first / "elsewhere", tmp_path / "elsewhere")
    units = [Group((first, second))] if grouped else [first, second]
    cycle(NOW, units)
    if dry:
        monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    ctx, result = cycle(NOW + 3 * DAY, units)
    assert result == units
    assert (ctx.would_free if dry else ctx.freed) == 102


def test_every_leftover_of_a_group_is_reported(tmp_path, cycle, monkeypatch, capsys):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    deny_unlink(monkeypatch, tmp_path, "data")  # so each moved unit leaves a rest in the trash
    cycle(NOW, [group])
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [group] and not first.exists() and not second.exists()
    assert ctx.deleted == 1 and len(ctx.errors) == 2
    assert "partial" not in capsys.readouterr().err


def test_delete_error_recorded_and_others_continue(tmp_path, cycle, monkeypatch):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    refuse(monkeypatch, first, PermissionError(errno.EACCES, "denied"))
    cycle(NOW, [first, second])
    ctx, result = cycle(NOW + 3 * DAY, [first, second])
    assert result == [second] and first.exists() and not second.exists()
    assert ctx.deleted == 1 and len(ctx.errors) == 1 and str(first) in ctx.errors[0]


@pytest.mark.parametrize("own_delete", [False, True])
def test_reap_marks_in_use_on_refusal(tmp_path, cycle, monkeypatch, capsys, own_delete):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    refuse(monkeypatch, unit, InUse(errno.EBUSY, "in use"))
    config = config_module.load()
    options = {"delete": lambda unit: bool(trash.remove(unit, config))} if own_delete else {}
    ctx, result = cycle(NOW + 3 * DAY, [unit], **options)
    assert result == [] and (unit / "data").read_text() == "x"
    assert ctx.errors == [] and ctx.deleted == 0
    assert ctx.state.last_used(unit) == NOW + 3 * DAY
    assert f"kept {unit}: in use" in capsys.readouterr().err


@pytest.fixture
def loaded(monkeypatch):
    """What `holds_loaded_file` answers per path, False unless a test states it. Errors are raised."""
    answers = {}

    def holds_loaded_file(path):
        answer = answers.get(path, False)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(platform, "holds_loaded_file", holds_loaded_file)
    return answers


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("answer", [True, InUse(errno.EBUSY, "being deleted")])
def test_a_unit_with_a_loaded_file_is_in_use(
    tmp_path, cycle, loaded, monkeypatch, capsys, dry, answer
):
    first, second, other = (make_unit(tmp_path, name) for name in "abc")
    group = Group((first, second))
    cycle(NOW, [group, other])
    loaded[second] = answer
    if dry:
        monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    ctx, result = cycle(NOW + 3 * DAY, [group, other])
    assert result == [other] and first.exists() and second.exists() and ctx.errors == []
    assert ctx.state.last_used(group) == NOW + 3 * DAY
    assert f"kept {first}: in use" in capsys.readouterr().err


@pytest.mark.parametrize("dry", [False, True])
def test_a_unit_whose_files_cannot_be_checked_stays_and_is_reported(
    tmp_path, cycle, loaded, monkeypatch, dry
):
    unit, other = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    cycle(NOW, [unit, other])
    loaded[unit] = PermissionError(errno.EACCES, "denied", str(unit / "data"))
    if dry:
        monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    ctx, result = cycle(NOW + 3 * DAY, [unit, other])
    assert result == [other] and unit.exists() and other.exists() == dry
    [error] = ctx.errors
    assert str(unit) in error and "denied" in error


def test_each_unit_is_checked_for_loaded_files_just_before_its_delete(tmp_path, cycle, monkeypatch):
    """A check of all units first would leave a program minutes to start in the last one."""
    units = [make_unit(tmp_path, name) for name in "ab"]
    fresh = make_unit(tmp_path, "fresh")
    cycle(NOW, units)
    seen = []

    def holds_loaded_file(path):
        seen.append((path, [unit.exists() for unit in units]))
        return False

    monkeypatch.setattr(platform, "holds_loaded_file", holds_loaded_file)
    cycle(NOW + 3 * DAY, [*units, fresh])
    assert seen == [(units[0], [True, True]), (units[1], [False, True])]


def test_a_file_that_an_own_delete_misses_is_an_error_not_a_vanished_unit(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    delete = lambda unit: os.unlink(tmp_path / "missing")
    ctx, result = cycle(NOW + 3 * DAY, [unit], delete=delete)
    assert result == [] and len(ctx.errors) == 1


def test_scan_error_recorded_and_others_continue(tmp_path, cycle):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    cycle(NOW, [first, second])

    def size(unit):
        if unit == first:
            raise PermissionError("denied")
        return 1

    ctx, result = cycle(NOW + 3 * DAY, [first, second], size=size)
    assert result == [second] and first.exists() and len(ctx.errors) == 1


# Keep callback and dry run =====


def test_keep_callback_applies_in_dry_run(tmp_path, cycle, monkeypatch, capsys):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    cycle(NOW, [first, second])
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    capsys.readouterr()
    keep = lambda unit: "pinned" if unit == first else None
    _, result = cycle(NOW + 3 * DAY, [first, second], keep=keep)
    err = capsys.readouterr().err
    assert result == [second]
    assert f"kept {first}: pinned" in err and f"would delete {second}" in err


def test_unit_listed_twice_counts_once_in_a_dry_run(tmp_path, cycle, monkeypatch, capsys):
    unit = make_unit(tmp_path)
    group = Group((make_unit(tmp_path, "a"), make_unit(tmp_path, "b")))
    cycle(NOW, [unit, group])
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [unit, group, unit, Group(group.members)])
    assert result == [unit, group]
    assert ctx.would_delete == 2
    assert capsys.readouterr().err.count(f"would delete {unit}") == 1


def test_keep_callback_in_a_real_run(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx, result = cycle(NOW + 3 * DAY, [unit], keep=lambda unit: "pinned")
    assert result == [] and unit.exists() and ctx.deleted == 0


def test_dry_run_changes_nothing(tmp_path, cycle, monkeypatch, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    state_file = tmp_path / "home" / ".local" / "state" / "housekeeping" / "demo.json"
    before = state_file.read_bytes()
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    assert dry_run()
    resets = []
    real = reap_module.look

    def spy(path, *, now, reset):
        resets.append(reset)
        return real(path, now=now, reset=reset)

    monkeypatch.setattr(reap_module, "look", spy)
    called = []
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [unit], delete=lambda unit: called.append(unit))
    assert result == [unit] and unit.exists() and called == [] and ctx.deleted == 0
    assert resets and not any(resets)
    assert state_file.read_bytes() == before
    assert f"would delete {unit}" in capsys.readouterr().err


def test_dry_run_creates_no_lock_or_state(tmp_path, begin, monkeypatch):
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    ctx = begin(NOW)
    ctx.state.record("u", NOW)
    ctx.state.save()
    assert not (tmp_path / "home" / ".local" / "state").exists()


# In-use check unknown =====


def test_unknown_in_use_at_start_deletes_nothing(tmp_path, cycle, used, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    used["paths"] = InUseUnknown("lsof gave nothing")
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [] and unit.exists() and ctx.deleted == 0
    assert len(ctx.errors) == 1
    assert f"kept {unit}: in-use check unknown" in capsys.readouterr().err
    assert ctx.state.last_used(unit) == NOW  # evidence and state are recorded as usual


def test_unknown_in_use_at_the_fresh_snapshot_deletes_nothing(tmp_path, cycle, used, begin):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    ctx = begin(NOW + 3 * DAY)
    used["paths"] = InUseUnknown("lsof gave nothing")
    assert reap(ctx, [unit], idle=TRACKED) == []
    assert unit.exists() and len(ctx.errors) == 1


# Context =====


def test_start_reads_the_clock_from_the_environment(begin):
    assert begin(NOW + 0.5).now == NOW + 0.5


def test_start_without_the_variable_uses_the_real_clock(monkeypatch, request):
    ctx = Context.start("demo")
    request.addfinalizer(ctx.close)
    assert ctx.now > NOW


def test_second_chore_instance_warns_and_exits_without_saving(tmp_path, begin, capsys):
    first = begin(NOW)
    first.state.record("u", NOW)
    first.state.save()
    state_file = tmp_path / "home" / ".local" / "state" / "housekeeping" / "demo.json"
    before = state_file.read_bytes()
    with pytest.raises(SystemExit) as stop:
        begin(NOW + DAY)
    assert stop.value.code == 0
    assert state_file.read_bytes() == before
    assert "WARNING: demo: another run holds the lock, so this run stops" in capsys.readouterr().err
    first.close()
    begin(NOW).close()  # the lock is free after close


def test_a_different_chore_does_not_wait(begin):
    begin(NOW, "one")
    begin(NOW, "two")


def test_path_key_rejects_empty_and_relative(tmp_path, begin, monkeypatch):
    config = tmp_path / "home" / ".config" / "housekeeping"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text(
        "chores:\n  demo:\n    good: ${HOME}/x\n    empty: ''\n    relative: a/b\n    number: 3\n"
    )
    ctx = begin(NOW)
    default = tmp_path / "default"
    assert ctx.path("good", default) == tmp_path / "home" / "x"
    assert ctx.path("absent", default) == default
    assert ctx.path("absent", None) is None
    assert ctx.errors == []
    for name in ("empty", "relative", "number"):
        assert ctx.path(name, default) is None
    assert len(ctx.errors) == 3 and "relative" in ctx.errors[1]


def test_unknown_key_warns_and_wrong_type_errors(tmp_path, begin, capsys):
    config = tmp_path / "home" / ".config" / "housekeeping"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text(
        "chores:\n  demo:\n    ok: 1\n    typo: 1\n    wrong: text\n    flag: 1\n    ratio: 1\n"
    )
    ctx = begin(NOW)
    ctx.keys({"ok": int, "wrong": int, "flag": bool, "ratio": float})
    err = capsys.readouterr().err
    assert "typo" in err and "WARNING" in err
    assert [e for e in ctx.errors if "wrong" in e] and [e for e in ctx.errors if "flag" in e]
    assert len(ctx.errors) == 2  # an int is a valid float; a bool is not an int
    assert ctx.section() == {"ok": 1, "typo": 1, "wrong": "text", "flag": 1, "ratio": 1}


def test_check_roots_reports_each_root_that_is_no_directory(tmp_path, begin):
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_text("x")
    (tmp_path / "other").write_text("x")
    ctx = begin(NOW)
    assert ctx.check_roots(tmp_path / "dir", tmp_path / "missing") is True
    assert ctx.errors == []
    assert ctx.check_roots(tmp_path / "file", tmp_path / "dir", tmp_path / "other") is False
    assert ctx.errors == [
        f"demo: {tmp_path / 'file'} is not a directory.",
        f"demo: {tmp_path / 'other'} is not a directory.",
    ]


def test_check_roots_reports_a_root_that_cannot_be_looked_at(tmp_path, begin):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    ctx = begin(NOW)
    assert ctx.check_roots(loop) is False
    assert len(ctx.errors) == 1 and ctx.errors[0].startswith(f"demo: {loop}: ")


def test_fail_with_a_path_counts_each_path_once_and_logs_each_message_once(begin, tmp_path, capsys):
    ctx = begin(NOW)
    capsys.readouterr()
    ctx.fail("first", path=tmp_path / "a")
    ctx.fail("again", path=tmp_path / "a")
    ctx.fail("first", path=tmp_path / "a")
    ctx.fail("other", path=tmp_path / "b")
    ctx.fail("nameless")
    ctx.fail("nameless")
    assert ctx.errors == ["first", "other", "nameless", "nameless"]
    logged = capsys.readouterr().err.splitlines()
    assert logged == [f"ERROR: {m}" for m in ("first", "again", "other", "nameless", "nameless")]


@pytest.mark.posix
def test_a_root_that_a_walk_reported_is_not_counted_again_by_check_roots(tmp_path, begin):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    ctx = begin(NOW)
    children(loop, errors=ctx.errors)
    assert len(ctx.errors) == 1
    assert ctx.check_roots(loop) is False
    assert len(ctx.errors) == 1


def test_a_unit_whose_read_failed_earlier_is_logged_but_not_counted_again(tmp_path, begin, capsys):
    unit = make_unit(tmp_path)
    ctx = begin(NOW)
    reap(ctx, [unit], idle=TRACKED)
    ctx.state.save()
    ctx.close()

    def size(unit):
        raise PermissionError(13, "denied", str(unit))

    ctx = begin(NOW + 3 * DAY)
    ctx.fail(f"{unit}: an earlier read failed", path=unit)
    reap(ctx, [unit], idle=TRACKED, size=size)
    assert len(ctx.errors) == 1 and unit.exists()
    assert "denied" in capsys.readouterr().err  # the different failure is not hidden


# Finish =====


def test_finish_exit_codes(tmp_path, begin, capsys):
    ctx = begin(NOW)
    ctx.deleted, ctx.freed = 2, 2048
    ctx.state.record("u", NOW)
    with pytest.raises(SystemExit) as stop:
        finish(ctx)
    assert stop.value.code == 0
    assert "freed 2 KiB in 2 units, 0 errors" in capsys.readouterr().err
    assert (tmp_path / "home" / ".local" / "state" / "housekeeping" / "demo.json").exists()
    ctx = begin(NOW)
    ctx.errors.append("boom")
    with pytest.raises(SystemExit) as stop:
        finish(ctx)
    assert stop.value.code == 1
    assert "1 errors" in capsys.readouterr().err


def test_unknown_in_use_with_nothing_due_still_fails_the_run(begin, used, capsys):
    used["paths"] = InUseUnknown("lsof gave nothing")
    ctx = begin(NOW)
    assert ctx.used is None and len(ctx.errors) == 1
    with pytest.raises(SystemExit) as stop:
        finish(ctx)
    assert stop.value.code == 1


def test_dry_run_finish_reports_planned_totals(tmp_path, cycle, begin, monkeypatch, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    monkeypatch.setenv("HOUSEKEEPING_DRY_RUN", "1")
    capsys.readouterr()
    ctx = begin(NOW + 3 * DAY)
    reap(ctx, [unit], idle=TRACKED, size=lambda unit: 2048)
    assert (ctx.deleted, ctx.freed) == (0, 0)
    with pytest.raises(SystemExit):
        finish(ctx)
    assert "would free 2 KiB in 1 units, 0 errors" in capsys.readouterr().err


def test_zero_idle_is_a_valid_rule(tmp_path, cycle):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit], idle=timedelta(0))
    _, result = cycle(NOW + 1, [unit], idle=timedelta(0))
    assert result == [unit]
    other = make_unit(tmp_path, "u2")
    os.utime(other, (NOW - 1, NOW - 1))
    _, result = cycle(NOW, [other], age=timedelta(0))
    assert result == [other]


def test_noatime_line_survives_log_units_false(tmp_path, cycle, monkeypatch, capsys):
    unit = make_unit(tmp_path)
    monkeypatch.setattr(reap_module, "look", seen(None, tracked=False))
    capsys.readouterr()
    cycle(NOW, [unit], log_units=False)
    assert "not tracked" in capsys.readouterr().err


def test_idle_size_comes_from_the_evidence_look(tmp_path, cycle, monkeypatch):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])
    calls = []
    real = reap_module.look

    def count(path, *, now, reset):
        calls.append(path)
        return real(path, now=now, reset=reset)

    monkeypatch.setattr(reap_module, "look", count)
    ctx, result = cycle(NOW + 3 * DAY, [unit])
    assert result == [unit] and len(calls) == 1 and ctx.freed > 0


# Refused and half-deleted groups =====


def test_group_with_a_refused_member_is_kept_whole(tmp_path, cycle, monkeypatch):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    refuse(monkeypatch, second, PermissionError(errno.EACCES, "denied"))
    cycle(NOW, [group])
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [] and (first / "data").exists() and (second / "data").exists()
    assert ctx.deleted == 0 and len(ctx.errors) == 1 and str(first) in ctx.errors[0]


def test_group_that_cannot_go_back_reports_both_errors(tmp_path, cycle, monkeypatch, capsys):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    recreate = lambda: make_unit(tmp_path, "a")
    refuse(monkeypatch, second, PermissionError(errno.EACCES, "denied"), before=recreate)
    cycle(NOW, [group])
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [group] and first.exists() and second.exists()
    assert ctx.deleted == 1
    back, refusal = ctx.errors
    assert "cannot move back" in back and "denied" in refusal
    logged = capsys.readouterr().err
    assert back in logged and refusal in logged


def test_mount_in_a_later_member_deletes_no_member(tmp_path, cycle, monkeypatch):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    real = trash.check_mounts

    def mount_in_second(path):
        if path == second:
            raise MountInUnit("holds a mount point")
        real(path)

    monkeypatch.setattr(trash, "check_mounts", mount_in_second)
    cycle(NOW, [group])
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [] and first.exists() and second.exists() and len(ctx.errors) == 1


# Vanishing and partial units =====


@pytest.mark.posix
def test_unreadable_parent_is_an_error_not_a_vanish(tmp_path, cycle):
    unit = make_unit(tmp_path)
    (tmp_path / "cache").chmod(0)
    try:
        ctx, result = cycle(NOW, [unit])
    finally:
        (tmp_path / "cache").chmod(0o755)
    assert result == [] and len(ctx.errors) == 1


def test_a_unit_that_lstat_may_not_see_is_an_error_not_a_vanish(tmp_path, cycle, monkeypatch):
    unit = make_unit(tmp_path)

    def denied(path):
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(platform, "lstat", denied)
    ctx, result = cycle(NOW, [unit])
    assert result == [] and len(ctx.errors) == 1


def test_unit_vanishing_after_the_decision_is_not_counted(tmp_path, cycle, capsys):
    unit = make_unit(tmp_path)
    cycle(NOW, [unit])

    def size(unit):
        shutil.rmtree(unit)
        return 5

    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [unit], size=size)
    assert result == [] and ctx.deleted == 0 and ctx.freed == 0 and ctx.errors == []
    assert "deleted" not in capsys.readouterr().err


def test_group_member_vanishing_after_the_decision_is_skipped(tmp_path, cycle):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    cycle(NOW, [group])
    measured = reap_module.look(second, now=NOW, reset=False).size

    def vanish_first(unit):
        shutil.rmtree(first)

    ctx, result = cycle(NOW + 3 * DAY, [group], keep=vanish_first)
    assert result == [group] and not second.exists() and ctx.errors == []
    assert ctx.deleted == 1 and ctx.freed == measured


def test_age_of_a_group_uses_the_first_member_that_exists(tmp_path, cycle):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    os.utime(second, (NOW - 3 * DAY, NOW - 3 * DAY))
    shutil.rmtree(first)
    _, result = cycle(NOW, [group], age=TRACKED)
    assert result == [group] and not second.exists()
    other = Group((tmp_path / "cache" / "x", tmp_path / "cache" / "y"))
    ctx, result = cycle(NOW, [other], age=TRACKED)
    assert result == [] and ctx.errors == []


def test_half_deleted_group_frees_only_the_removed_members(tmp_path, cycle, monkeypatch):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    recreate = lambda: make_unit(tmp_path, "a")
    refuse(monkeypatch, second, PermissionError(errno.EACCES, "denied"), before=recreate)
    measured = reap_module.look(first, now=NOW, reset=False).size
    cycle(NOW, [group])
    ctx, result = cycle(NOW + 3 * DAY, [group])
    assert result == [group] and ctx.freed == measured


def test_half_deleted_group_with_a_whole_unit_size_logs_partial(
    tmp_path, cycle, monkeypatch, capsys
):
    first, second = make_unit(tmp_path, "a"), make_unit(tmp_path, "b")
    group = Group((first, second))
    recreate = lambda: make_unit(tmp_path, "a")
    refuse(monkeypatch, second, PermissionError(errno.EACCES, "denied"), before=recreate)
    cycle(NOW, [group])
    capsys.readouterr()
    ctx, result = cycle(NOW + 3 * DAY, [group], size=lambda unit: 1000)
    assert result == [group] and ctx.freed == 0 and ctx.deleted == 1
    assert f"deleted {first} (partial)" in capsys.readouterr().err


@pytest.mark.posix
def test_member_with_an_unreadable_subdirectory_is_removed_without_a_walk(
    tmp_path, cycle, monkeypatch
):
    unit = Group((make_unit(tmp_path), make_unit(tmp_path, "other")))
    locked = unit.members[0] / "locked"
    locked.mkdir()
    (locked / "f").write_text("x")
    locked.chmod(0)

    def walk(path, *, now, reset):
        pytest.fail(f"walked {path}")

    monkeypatch.setattr(reap_module, "look", walk)
    monkeypatch.setattr(evidence, "look", walk)
    options = {"evidence": lambda unit: NOW - 3 * DAY, "size": lambda unit: 1, "age": TRACKED}
    try:
        ctx, result = cycle(NOW, [unit], **options)
    finally:
        if locked.exists():
            locked.chmod(0o755)
    assert result == [unit] and ctx.errors == [] and not unit.members[0].exists()


@pytest.mark.posix
def test_unit_with_an_unreadable_subdirectory_is_deleted_when_idle(tmp_path, cycle):
    unit = make_unit(tmp_path)
    for name in ("a", "b", "c"):
        (unit / name / "sub").mkdir(parents=True)
        (unit / name / "sub" / "f").write_text("x")
    # The walk follows the listing order, so readable subtrees come before the locked one.
    last = [name for name in os.listdir(unit) if (unit / name).is_dir()][-1]
    locked = unit / last
    locked.chmod(0)
    try:
        cycle(NOW, [unit])
        ctx, result = cycle(NOW + 3 * DAY, [unit])
    finally:
        if locked.exists():
            locked.chmod(0o755)
    assert result == [unit] and ctx.errors == [] and not unit.exists()


# A real process =====

HOLD = (
    "import os, sys; f = open(os.environ['HK_PATH']); print('ready', flush=True); sys.stdin.read()"
)


def test_held_open_unread_unit_kept_through_reap(tmp_path, cycle, monkeypatch):
    monkeypatch.setattr(reap_module, "used_paths", inuse.used_paths)
    unit = make_unit(tmp_path)
    os.utime(unit / "data", (1.0, 1.0))  # unread: the atime is old
    cycle(NOW, [unit])
    env = {**os.environ, "HK_PATH": str(unit / "data")}
    child = subprocess.Popen(
        [sys.executable, "-c", HOLD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        ctx, result = cycle(NOW + 3 * DAY, [unit])
        assert result == [] and unit.exists()
        assert ctx.state.last_used(unit) == NOW + 3 * DAY
    finally:
        child.stdin.close()
        child.wait()
    _, result = cycle(NOW + 6 * DAY + 1, [unit])
    assert result == [unit]
