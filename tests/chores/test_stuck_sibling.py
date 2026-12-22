"""A sibling that cannot be deleted never delays or stops the cleaning of anything else.

A sibling is a unit that a chore renamed to delete it in place. Every purge renames it again.
"""

import os
from dataclasses import dataclass

import pytest
from conftest import purge_in_vain, siblings_in, stuck_sibling
from dirfixtures import DAY, chore, make_dir, make_file, state_units
from test_root_is_file import fake_tool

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
        make_file(unit) if unit.suffix == ".patch" else make_dir(unit)
        if unit.parent.name == "environments-v2":
            make_file(unit / "pyvenv.cfg")
    parents = sorted({unit.parent for unit in units})
    for parent in parents:
        stuck_sibling(parent, outside, *([root / case.archive] if case.archive else []))
    settings = {} if case.asks_tool else {"root": str(root)}
    if name in ("uv", "brew"):
        settings["executable"] = str(fake_tool(tmp_path, name, root))
    for night in (now, now + 100 * DAY):
        assert len(purge_in_vain()) == len(parents)
        result = chore(name, home, night, settings=settings)
        assert result.returncode == 0, result.stderr
        assert "housekeeping-trash" not in result.stderr
    assert [unit for unit in units if unit.exists()] == []
    assert [len(siblings_in(parent)) for parent in parents] == [1] * len(parents)
    assert not any("housekeeping-trash" in unit for unit in state_units(name))


def newest_time(root):
    """The newest time below `root` that can count as use, without the siblings."""
    times = []
    for top, dirs, files in root.walk():
        dirs[:] = [name for name in dirs if not name.startswith(".housekeeping-trash-")]
        for info in (os.lstat(top / name) for name in [*dirs, *files]):
            times += [info.st_atime, info.st_mtime, info.st_ctime]
    return max(times)


def test_a_purge_that_fails_every_night_does_not_keep_the_diffoci_store(home, tmp_path):
    """The night falls when the store is idle for 2 days, and the last rename of the sibling is not."""
    root = tmp_path / "root"
    make_dir(root / "blobs")
    make_file(root / "diffoci.db")
    stuck_sibling(root)
    used = newest_time(root)
    assert chore("diffoci", home, used, root=root).returncode == 0
    used = newest_time(root)
    renamed = used
    while renamed < used + 0.001:  # until the clock of the file system has moved on
        [message] = purge_in_vain()
        assert "Too many open files" in message
        [sibling] = siblings_in(root)
        renamed = sibling.lstat().st_ctime
    result = chore("diffoci", home, (used + renamed) / 2 + 2 * DAY, root=root)
    assert result.returncode == 0, result.stderr
    assert list(root.iterdir()) == [sibling]


def test_an_environment_group_directory_goes_once_its_stuck_sibling_is_gone(home, now, tmp_path):
    root = tmp_path / "root"
    group = root / "environments-v2" / "group"
    make_file(group / "x.lock")
    stuck_sibling(group)
    settings = {"root": str(root), "executable": str(fake_tool(tmp_path, "uv", root))}
    for night in (now, now + 3 * DAY):
        assert chore("uv", home, night, settings=settings).returncode == 0
    [sibling] = siblings_in(group)
    assert list(group.iterdir()) == [sibling]
    sibling.rename(tmp_path / "deleted by hand")
    result = chore("uv", home, now + 4 * DAY, settings=settings)
    assert result.returncode == 0, result.stderr
    assert not group.exists()


@pytest.mark.parametrize(
    ("hub", "xet"), [("cache/hub", "cache"), ("hub", "hub/models--org--x")], ids=["hub", "xet"]
)
def test_a_huggingface_unit_never_holds_the_other_root(home, now, tmp_path, hub, xet):
    """A purge renames siblings in a root, and that would count as use of a unit that holds it."""
    env = {"HF_HUB_CACHE": str(tmp_path / hub), "HF_XET_CACHE": str(tmp_path / xet)}
    old = [make_dir(tmp_path / hub / "models--org--old"), make_dir(tmp_path / xet / "old")]
    kept = make_file(tmp_path / hub / "version.txt")
    for night in (now, now + 3 * DAY):
        result = chore("huggingface", home, night, env=env)
        assert result.returncode == 0, result.stderr
    assert not any(path.exists() for path in old)
    assert kept.exists() and (tmp_path / xet).is_dir()
