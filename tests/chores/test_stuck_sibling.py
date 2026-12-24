"""A sibling that cannot be deleted never delays or stops the cleaning of anything else.

A sibling is a unit that a chore renamed to delete it in place. The first purge claims it by a rename.
"""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import purge_in_vain, run_chore, siblings_in, simulate_now, stuck_sibling
from dirfixtures import DAY, chore, make_dir, make_file, state_units
from toolfixtures import naming_tool

from housekeeping import sibling_dirs
from housekeeping.config import Config
from housekeeping.trash import purge

pytest_plugins = ["dirplugin"]  # the fixtures home and now


@dataclass(frozen=True)
class Case:
    units: tuple[str, ...]  # below the root; `*.patch` is a file, anything else a directory
    archive: str | None = None  # an archive that every sibling links to
    asks_tool: bool = False  # the chore gets its root from its tool, not from the key `root`


UV = ("archive-v0/a1", "environments-v2/venv")
CASES = {
    "uv": Case(
        (*UV, "wheels-v7/index/x", "environments-v2/group/x.lock", ".tmpabc", "builds-v0/x", "simple-v1/pypi/x",
         "git-v0/db/x", "git-v0/checkouts/x"),
        archive="archive-v0/a1",
    ),
    "prek": Case(
        ("repos/x", "hooks/x", "scratch/x", "tools/x", "cache/go/x", "patches/x.patch",
         "cache/uv/wheels-v7/index",
         *(f"cache/uv/{unit}" for unit in UV)),
        archive="cache/uv/archive-v0/a1",
    ),
    "pre-commit": Case(("repoabc", "patch1.patch")),
    "npm": Case(("content-v2/sha512/aa/bb/x", "index-v5/aa/bb/x", "tmp/x")),
    "brew": Case(("downloads/x",), asks_tool=True),
    "huggingface": Case(("hub/models--org--x", "xet/x")),
    "bazelisk": Case(("downloads/sha256/x", "downloads/metadata/x", "downloads/_tmp/x")),
    "diffoci": Case(("blobs", "diffoci.db")),
    "cargo-xwin": Case(("xwin",)),
    "vscode-cpptools": Case(("aa", "ipch/bb")),
}  # fmt: skip


@pytest.mark.parametrize("name", CASES)
def test_everything_beside_a_stuck_sibling_is_cleaned(name, home, now, tmp_path):
    """The siblings hold links that would keep an archive, or put every reference in doubt."""
    case = CASES[name]
    root, outside = tmp_path / "root", make_dir(tmp_path / "outside")
    units = [root / unit for unit in case.units]
    for unit in units:
        make_file(unit) if unit.suffix == ".patch" else make_dir(unit, "data.msgpack")
        if unit.parent.name == "environments-v2":
            make_file(unit / "pyvenv.cfg")
    parents = sorted({unit.parent for unit in units})
    for parent in parents:
        stuck_sibling(parent, outside, *([root / case.archive] if case.archive else []))
    settings = {} if case.asks_tool else {"root": str(root)}
    if name in ("uv", "brew"):
        settings["executable"] = str(naming_tool(tmp_path / "bin" / name, name, root).path)
    for night in (now, now + 100 * DAY):
        assert len(purge_in_vain()) == len(parents)
        result = chore(name, home, night, settings=settings)
        assert result.returncode == 0, result.stderr
        assert "housekeeping-trash" not in result.stderr
    assert [unit for unit in units if unit.exists()] == []
    assert [len(siblings_in(parent)) for parent in parents] == [1] * len(parents)
    assert not any("housekeeping-trash" in unit for unit in state_units(name))


def newest_time(root):
    """The newest time below `root` that can count as use, without what belongs to the purge."""
    times = []
    for top, dirs, files in root.walk():
        dirs[:] = [name for name in dirs if not name.startswith(".housekeeping-trash")]
        for info in (os.lstat(top / name) for name in [*dirs, *files]):
            times += [info.st_atime, info.st_mtime, info.st_ctime]
    return max(times)


def pass_time(after, tmp_path):
    """Return once the file system gives new changes a later time than `after`."""
    probe = tmp_path / "probe"
    probe.touch()
    while probe.stat().st_ctime < after + 0.001:
        probe.touch()


@pytest.mark.posix  # compares ctimes, which are creation times on Windows
def test_a_purge_that_fails_does_not_keep_the_diffoci_store(home, tmp_path):
    """The night falls when the store is idle for 2 days, and the claim of the sibling is not."""
    root = tmp_path / "root"
    make_dir(root / "blobs")
    make_file(root / "diffoci.db")
    stuck_sibling(root)
    used = newest_time(root)
    assert chore("diffoci", home, used, root=root).returncode == 0
    used = newest_time(root)
    pass_time(used, tmp_path)
    [message] = purge_in_vain()
    assert "Too many open files" in message
    [sibling] = siblings_in(root)
    claimed = sibling.lstat().st_ctime
    assert claimed > used
    result = chore("diffoci", home, (used + claimed) / 2 + 2 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert list(root.iterdir()) == [sibling]


@pytest.fixture
def immutable(tmp_path):
    """Make files that nobody can unlink, although this user owns their directory."""

    def make(path):
        make_file(path)
        os.chflags(path, stat.UF_IMMUTABLE)

    yield make
    for top, _, files in tmp_path.walk():
        for name in files:
            os.chflags(top / name, 0, follow_symlinks=False)


@pytest.mark.macos
@pytest.mark.parametrize("via", ["in place", "trash"])
def test_a_leftover_inside_a_unit_of_another_chore_does_not_keep_it(home, tmp_path, immutable, via):
    """The uv chore left it in a directory that is one unit for prek, whose uv cache it is."""
    root = tmp_path / "root"
    unit = root / "cache" / "uv" / "wheels-v7" / "index"
    make_dir(unit / "wheel")
    if via == "trash":
        trash_dirs, entry = [str(unit)], unit / ".housekeeping-trash" / "0123456789abcdef"
    else:
        trash_dirs, entry = [], unit / ".housekeeping-trash-0123456789abcdef"
        sibling_dirs.remember(Path(os.path.realpath(unit)))
    immutable(entry / "inner" / "stuck")
    document = {"trash-dirs": trash_dirs, "chores": {"prek": {"root": str(root)}}}
    config = Config(
        trash_dirs=tuple(map(Path, trash_dirs)),
        log_path=None, log_count=5, log_age=None, log_size=None,
    )  # fmt: skip
    prek = lambda night: run_chore("prek", home, document, simulate_now(night))

    assert len(purge(config)) == 1  # the claim, which can count as a use once
    used = newest_time(root)
    assert prek(used).returncode == 0
    used = newest_time(root)
    pass_time(used, tmp_path)
    for _ in range(3):
        [message] = purge(config)
        assert "stuck" in message
    [stuck] = unit.rglob("stuck")
    changed = stuck.parent.stat().st_ctime
    assert changed > used  # the failed delete tried to grant itself the directory

    result = prek((used + changed) / 2 + 2 * DAY)
    assert not unit.exists(), result.stderr
    assert result.returncode == 1 and "stuck" in result.stderr
    [message] = purge(config)
    assert "stuck" in message


def test_an_environment_group_directory_goes_once_its_stuck_sibling_is_gone(home, now, tmp_path):
    root = tmp_path / "root"
    group = root / "environments-v2" / "group"
    make_file(group / "x.lock")
    stuck_sibling(group)
    uv = naming_tool(tmp_path / "bin" / "uv", "uv", root)
    settings = {"root": str(root), "executable": str(uv.path)}
    for night in (now, now + 3 * DAY):
        assert chore("uv", home, night, settings=settings).returncode == 0
    [sibling] = siblings_in(group)
    assert list(group.iterdir()) == [sibling]
    assert chore("uv", home, now + 4 * DAY, settings=settings).returncode == 0
    dry = chore("uv", home, now + 7 * DAY, settings=settings, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert dry.returncode == 0 and "would delete" not in dry.stderr
    for night, stays in ((now + 7 * DAY, True), (now + 8 * DAY, False)):
        if not stays:
            sibling.rename(tmp_path / "deleted by hand")
        result = chore("uv", home, night, settings=settings)
        assert result.returncode == 0, result.stderr
        assert group.exists() is stays


@pytest.mark.parametrize("name", ["diffoci", "cargo-xwin"])
def test_a_trash_dir_in_the_root_is_no_unit(name, home, now, tmp_path):
    """`trash-dirs` names the root itself, so the chore finds its own trash directory there."""
    root = tmp_path / "root"
    trash = root / ".housekeeping-trash"
    trash.mkdir(parents=True)
    for unit in CASES[name].units:
        make_dir(root / unit)
    document = {"trash-dirs": [str(root)], "chores": {name: {"root": str(root)}}}
    for night in (now, now + 3 * DAY):
        result = run_chore(name, home, document, simulate_now(night))
        assert result.returncode == 0, result.stderr
    assert list(root.iterdir()) == [trash]
    assert list(trash.iterdir()) == []
