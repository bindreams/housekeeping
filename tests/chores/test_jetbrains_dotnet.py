import json
import os
import subprocess
import sys
import time

import pytest
from conftest import run_chore, simulate_now, stamp
from dirfixtures import dry_run_changes_nothing

from housekeeping import config

DAY = 86400
CHORE = "jetbrains-dotnet"
MARKER = ".LocalPackageMeta.v1.sexp"


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


@pytest.fixture
def share(home):
    """`~/.local/share/JetBrains`: the tree that both platforms have."""
    return home / ".local" / "share" / "JetBrains"


@pytest.fixture
def support(home):
    """`A`, the JetBrains directory in `~/Library/Application Support`."""
    return home / "Library" / "Application Support" / "JetBrains"


@pytest.fixture
def held():
    """Start a child that holds a file open and prints `ready`. It stops when stdin closes."""
    children = []

    def start(path):
        code = "import os, sys; f = open(os.environ['HK_PATH']); print('ready', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "HK_PATH": str(path)},
        )
        children.append(child)
        assert child.stdout.readline().strip() == "ready"

    yield start
    for child in children:
        child.stdin.close()
        child.wait()


def chore(home, at, env=None):
    return run_chore(CHORE, home, None, {**simulate_now(at), **(env or {})})


def make_dir(path, name="data"):
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("x")
    return path


def make_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


def stamp_tree(path, at):
    if path.is_dir() and not path.is_symlink():
        for top, dirs, files in path.walk():
            for name in [*dirs, *files]:
                stamp(top / name, at)
    stamp(path, at)


def two_nights(home, now, *fresh, env=None):
    """Run on night one, mark each `fresh` path as used on night three, run again."""
    assert chore(home, now, env).returncode == 0
    for path in fresh:
        stamp_tree(path, now + 3 * DAY)
    result = chore(home, now + 3 * DAY, env)
    assert result.returncode == 0, result.stderr
    return result


def state_json():
    return json.loads((config.state_dir() / f"{CHORE}.json").read_text())


def make_pkg(root, name):
    """A NuGet package directory and its marker file."""
    return make_dir(root / name), make_file(root / f"{name}{MARKER}")


# Idle units =====


@pytest.mark.parametrize(
    "parent",
    [
        "dotnet-cmd",
        "TestTools",
        "Transient/Rider/v251",
        "BuildCache/solution",
    ],
)
def test_units_reaped_when_idle(home, share, now, parent):
    old = make_dir(share / parent / "old")
    fresh = make_dir(share / parent / "fresh")
    two_nights(home, now, fresh)
    assert not old.exists() and fresh.exists()
    assert (share / parent).is_dir()


def test_transient_and_build_cache_keep_their_upper_levels(home, share, now):
    unit = make_dir(share / "Transient" / "Rider" / "v251" / "old")
    cache = make_dir(share / "BuildCache" / "solution" / "old")
    make_file(share / "BuildCache" / "solution" / "plain-file")
    two_nights(home, now)
    assert not unit.exists() and not cache.exists()
    assert (share / "Transient" / "Rider" / "v251").is_dir()
    assert (share / "BuildCache" / "solution").is_dir()
    assert (share / "BuildCache" / "solution" / "plain-file").exists()  # dirs_only


def test_running_sdk_kept(home, share, now, held):
    running = make_dir(share / "dotnet-cmd" / "sdk-running")
    idle = make_dir(share / "dotnet-cmd" / "sdk-idle")
    held(running / "data")
    result = two_nights(home, now)
    assert running.exists() and not idle.exists()
    assert "kept" in result.stderr and "in use" in result.stderr


def test_group_kept_when_a_member_is_in_use(home, share, now, held):
    root = share / "~" / "NugetLocalRestore"
    pkg, marker = make_pkg(root, "Held.Package.1.0.0")
    other, other_marker = make_pkg(root, "Idle.Package.2.0.0")
    held(marker)
    two_nights(home, now)
    assert pkg.exists() and marker.exists()
    assert not other.exists() and not other_marker.exists()


# Fine-grained units =====


def test_transient_nuget_and_solution_caches_are_fine_grained(home, share, now):
    version = share / "Transient" / "Rider" / "v251"
    stale = make_dir(version / "SolutionCaches" / "stale.1")
    open_solution = make_dir(version / "SolutionCaches" / "open.2")
    gone_pkg, gone_marker = make_pkg(version / "NugetLocalRestore", "Gone.1.0")
    kept_pkg, kept_marker = make_pkg(version / "NugetLocalRestore", "Kept.1.0")
    lone_marker = make_file(version / "NugetLocalRestore" / f"Lone.1.0{MARKER}")
    lone_pkg = make_dir(version / "NugetLocalRestore" / "Lone.2.0")
    plain = make_dir(version / "ShellCaches")
    two_nights(home, now, open_solution, kept_pkg)
    assert not stale.exists() and open_solution.exists()
    assert not gone_pkg.exists() and not gone_marker.exists()
    assert kept_pkg.exists() and kept_marker.exists()
    assert not lone_marker.exists() and not lone_pkg.exists()
    assert not plain.exists()
    assert (version / "SolutionCaches").is_dir() and (version / "NugetLocalRestore").is_dir()
    units = state_json()["units"]
    assert str(version / "SolutionCaches") not in units
    assert str(version / "NugetLocalRestore") not in units
    assert str(kept_marker) in units and str(kept_pkg) not in units  # marker names the group


@pytest.mark.parametrize("parent", ["", "Rider", "Rider/v251"], ids=["depth1", "depth2", "depth3"])
def test_nuget_and_solution_caches_are_fine_grained_at_depth_1_to_3(home, share, now, parent):
    base = share / "Transient" / parent
    stale = make_dir(base / "SolutionCaches" / "stale.1")
    open_solution = make_dir(base / "SolutionCaches" / "open.2")
    gone_pkg, gone_marker = make_pkg(base / "NugetLocalRestore", "Gone.1.0")
    kept_pkg, kept_marker = make_pkg(base / "NugetLocalRestore", "Kept.1.0")
    lone_marker = make_file(base / "NugetLocalRestore" / f"Lone.1.0{MARKER}")
    lone_pkg = make_dir(base / "NugetLocalRestore" / "Lone.2.0")
    two_nights(home, now, open_solution, kept_pkg)
    assert not stale.exists() and open_solution.exists()
    assert not gone_pkg.exists() and not gone_marker.exists()
    assert kept_pkg.exists() and kept_marker.exists()
    assert not lone_marker.exists() and not lone_pkg.exists()
    assert (base / "SolutionCaches").is_dir() and (base / "NugetLocalRestore").is_dir()
    units = state_json()["units"]
    assert str(base / "SolutionCaches") not in units
    assert str(base / "NugetLocalRestore") not in units
    assert str(kept_marker) in units and str(kept_pkg) not in units


def test_directory_below_a_depth_3_unit_belongs_to_the_unit(home, share, now):
    version = share / "Transient" / "Rider" / "v251"
    fresh = make_dir(version / "Shell" / "SolutionCaches" / "fresh")
    stale = make_dir(version / "Other" / "SolutionCaches" / "stale")
    two_nights(home, now, fresh)
    assert fresh.exists() and not stale.exists() and not (version / "Other").exists()
    units = state_json()["units"]
    assert str(version / "Shell") in units
    assert not any(unit.startswith(str(version / "Shell" / "SolutionCaches")) for unit in units)


def test_a_failing_scan_in_transient_is_one_error(home, share, now):
    make_dir(share / "Transient" / "Rider" / "v251" / "x")
    locked = make_dir(share / "Transient" / "Rider" / "v252")
    locked.chmod(0)
    try:
        result = chore(home, now)
    finally:
        locked.chmod(0o700)
    assert result.returncode == 1
    assert result.stderr.count(str(locked)) == 1
    assert "1 errors" in result.stderr


def test_every_nuget_local_restore_under_transient_is_paired(home, share, now):
    roots = [
        share / "Transient" / "Shared" / "vAny" / "NugetLocalRestore",
        share / "Transient" / "Rider" / "v252" / "NugetLocalRestore",
    ]
    made = [make_pkg(root, "Pkg.1.0") for root in roots]
    two_nights(home, now)
    assert not any(path.exists() for pair in made for path in pair)
    assert all(root.is_dir() for root in roots)


def test_nuget_pairs_in_the_share_tree(home, share, now):
    root = share / "~" / "NugetLocalRestore"
    pkg, marker = make_pkg(root, "Pkg.1.0")
    fresh_pkg, fresh_marker = make_pkg(root, "Fresh.1.0")
    two_nights(home, now, fresh_pkg)
    assert not pkg.exists() and not marker.exists()
    assert fresh_pkg.exists() and fresh_marker.exists()
    assert root.is_dir()


def test_symlink_entry_of_solution_caches_is_removed_not_followed(home, share, now, tmp_path):
    caches = share / "Transient" / "Rider" / "v251" / "SolutionCaches"
    target = make_dir(tmp_path / "elsewhere")
    caches.mkdir(parents=True)
    (caches / "link").symlink_to(target)
    two_nights(home, now)
    assert not os.path.lexists(caches / "link")
    assert (target / "data").exists()


# Symlinks =====

_ROOTS = [
    ("dotnet-cmd", "old"),
    ("TestTools", "old"),
    ("Transient", "Rider/v251/old"),
    ("Transient", "Rider/v251/SolutionCaches/old"),
    ("BuildCache", "solution/old"),
    ("~", "NugetLocalRestore/Pkg.1.0"),
    ("~/NugetLocalRestore", "Pkg.1.0"),
]


@pytest.mark.parametrize(("root", "inner"), _ROOTS)
def test_symlinked_root_is_never_followed(home, share, now, tmp_path, root, inner):
    target = make_dir(tmp_path / "target" / inner)
    link = share / root
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(tmp_path / "target")
    result = two_nights(home, now)
    assert target.exists() and link.is_symlink()
    assert result.stderr.count(f"{link} is a symlink") == 1


def test_symlinked_jetbrains_directory_is_followed_and_a_symlink_below_it_is_skipped(
    home, share, now, tmp_path
):
    real = tmp_path / "real"
    old_cmd = make_dir(real / "dotnet-cmd" / "old")
    old_transient = make_dir(real / "Transient" / "Rider" / "v251" / "old")
    skipped = make_dir(tmp_path / "elsewhere" / "old")
    (real / "TestTools").symlink_to(tmp_path / "elsewhere")
    share.parent.mkdir(parents=True)
    share.symlink_to(real)
    result = two_nights(home, now)
    assert share.is_symlink()
    assert not old_cmd.exists() and not old_transient.exists()
    assert skipped.exists()
    assert result.stderr.count(f"{real / 'TestTools'} is a symlink") == 1
    assert f"{share} resolves to {real}" in result.stderr
    assert str(old_cmd) in state_json()["units"]


@pytest.mark.macos
def test_symlinked_application_support_directory_is_followed(home, support, now, tmp_path):
    real = tmp_path / "real"
    old = make_dir(real / "Local" / "Transient" / "Rider" / "v251" / "old")
    support.parent.mkdir(parents=True)
    support.symlink_to(real)
    result = two_nights(home, now)
    assert not old.exists()
    assert f"{support} resolves to {real}" in result.stderr


@pytest.mark.parametrize(
    "level", ["product", "version", "solution_caches", "nuget_local_restore", "depth1", "depth2"]
)
def test_symlinked_transient_levels_are_never_followed(home, share, now, tmp_path, level):
    inside = make_dir(tmp_path / "target" / "y")
    pkg, marker = make_pkg(tmp_path / "target", "Pkg.1.0")
    transient = share / "Transient"
    if level == "product":
        transient.mkdir(parents=True)
        link = transient / "Rider"
        link.symlink_to(tmp_path / "target")
    elif level == "version":
        (transient / "Rider").mkdir(parents=True)
        link = transient / "Rider" / "v251"
        link.symlink_to(tmp_path / "target")
    else:
        parent = {"depth1": transient, "depth2": transient / "Rider"}.get(
            level, transient / "Rider" / "v251"
        )
        name = "SolutionCaches" if level != "nuget_local_restore" else "NugetLocalRestore"
        parent.mkdir(parents=True)
        link = parent / name
        link.symlink_to(tmp_path / "target")
    result = two_nights(home, now)
    assert inside.exists() and pkg.exists() and marker.exists()
    assert result.stderr.count(f"{link} is a symlink") == 1


@pytest.mark.parametrize("name", ["NugetLocalRestore", "SolutionCaches"])
def test_idle_plain_file_named_like_a_special_directory_at_depth_3_is_a_unit(
    home, share, now, name
):
    plain = make_file(share / "Transient" / "Rider" / "v251" / name)
    two_nights(home, now)
    assert not plain.exists()


@pytest.mark.parametrize("name", ["NugetLocalRestore", "SolutionCaches"])
def test_fresh_plain_file_named_like_a_special_directory_at_depth_3_is_kept(home, share, now, name):
    plain = make_file(share / "Transient" / "Rider" / "v251" / name)
    two_nights(home, now, plain)
    assert plain.exists()
    assert str(plain) in state_json()["units"]


@pytest.mark.parametrize("name", ["NugetLocalRestore", "SolutionCaches"])
@pytest.mark.parametrize("parent", ["", "Rider"], ids=["depth1", "depth2"])
def test_plain_file_named_like_a_special_directory_at_depth_1_or_2_is_skipped(
    home, share, now, parent, name
):
    plain = make_file(share / "Transient" / parent / name)
    two_nights(home, now)
    assert plain.exists()
    assert str(plain) not in state_json().get("units", {})


def test_missing_trees_are_no_error(home, now):
    result = chore(home, now)
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_stray_config_key_is_warned_about(home, now):
    config = {"chores": {CHORE: {"stray": 1}}}
    result = run_chore(CHORE, home, config, simulate_now(now))
    assert result.returncode == 0, result.stderr
    assert "WARNING: jetbrains-dotnet: unknown key 'stray' in the config" in result.stderr


# Dry run =====


def test_jetbrains_dotnet_dry_run_changes_nothing(home, share, now):
    version = share / "Transient" / "Rider" / "v251"
    units = [
        make_dir(share / "dotnet-cmd" / "old"),
        make_dir(share / "TestTools" / "old"),
        make_dir(version / "x"),
        make_dir(version / "SolutionCaches" / "stale"),
        make_dir(share / "BuildCache" / "solution" / "old"),
    ]
    for root in (version / "NugetLocalRestore", share / "~" / "NugetLocalRestore"):
        _, marker = make_pkg(root, "Pkg.1.0")
        units.append(marker)  # a package and its marker are one unit, named by the marker
    dry_run_changes_nothing(CHORE, home, now, units)


# macOS: the Application Support tree =====


@pytest.mark.macos
def test_macos_units_reaped_when_idle(home, support, now):
    transient = make_dir(support / "Local" / "Transient" / "Rider" / "v251" / "old")
    caches = make_dir(support / "Local" / "Transient" / "Rider" / "v251" / "SolutionCaches" / "old")
    pkg, marker = make_pkg(
        support / "Local" / "Transient" / "Rider" / "v251" / "NugetLocalRestore", "P.1"
    )
    build = make_dir(support / "BuildCache" / "solution" / "old")
    keep = make_dir(support / "BuildCache" / "solution" / "fresh")
    two_nights(home, now, keep)
    assert not any(path.exists() for path in (transient, caches, pkg, marker, build))
    assert keep.exists()
    assert (support / "BuildCache" / "solution").is_dir()
    assert (support / "Local" / "Transient" / "Rider" / "v251" / "SolutionCaches").is_dir()


@pytest.mark.macos
def test_settings_never_touched(home, support, now):
    roots = [support / "Local" / name for name in ("Shared", "InspectCode", "ReSharper", "Tests")]
    roots += [support / ide for ide in ("Rider2025.1", "IntelliJIdea2025.1")]
    for root in roots:
        stamp_tree(make_dir(root / "options"), now - 400 * DAY)
        stamp_tree(root, now - 400 * DAY)
    control = make_dir(support / "BuildCache" / "solution" / "old")
    result = two_nights(home, now)
    assert not control.exists()  # the chore ran
    assert all((root / "options" / "data").exists() for root in roots)
    assert not any(str(root) in result.stderr for root in roots)
    assert not any(unit.startswith(str(root)) for root in roots for unit in state_json()["units"])


@pytest.mark.macos
def test_nuget_package_and_marker_go_together(home, support, now):
    root = support / "Local" / "~" / "NugetLocalRestore"
    gone, gone_marker = make_pkg(root, "Gone.1.0")
    kept, kept_marker = make_pkg(root, "Kept.1.0")
    lone_marker = make_file(root / f"Lone.1.0{MARKER}")
    lone_pkg = make_dir(root / "Lone.2.0")
    two_nights(home, now, kept)
    assert not gone.exists() and not gone_marker.exists()
    assert kept.exists() and kept_marker.exists()  # the fresh package keeps its old marker
    assert not lone_marker.exists() and not lone_pkg.exists()
    assert root.is_dir()
    units = state_json()["units"]
    assert str(gone_marker) in units and str(gone) not in units  # the marker goes first


@pytest.mark.macos
def test_symlinked_local_directory_warns_once(home, support, now, tmp_path):
    make_dir(tmp_path / "target" / "Transient" / "Rider" / "v251" / "old")
    make_dir(tmp_path / "target" / "~" / "NugetLocalRestore" / "Pkg.1.0")
    support.mkdir(parents=True)
    (support / "Local").symlink_to(tmp_path / "target")
    result = two_nights(home, now)
    assert (tmp_path / "target" / "Transient" / "Rider" / "v251" / "old").exists()
    assert result.stderr.count(f"{support / 'Local'} is a symlink") == 1
