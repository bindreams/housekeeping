import json
import os
import time

import pytest
from conftest import run_chore, simulate_now, stamp
from dirfixtures import read_tree, snapshot

from housekeeping import config
from housekeeping.state import VERSION

DAY = 86400
CHORE = "jetbrains-monorepo"


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


@pytest.fixture
def bazel_root(tmp_path):
    return tmp_path / "bazel-root"


@pytest.fixture
def jetbrains(home):
    return config.cache_dir() / "JetBrains"


def chore(home, bazel_root, at, env=None):
    section = {} if bazel_root is None else {"bazel-root": str(bazel_root)}
    return run_chore(CHORE, home, {"chores": {CHORE: section}}, {**simulate_now(at), **(env or {})})


def make_dir(path, name="data"):
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text("x")
    return path


def stamp_tree(path, at):
    for top, dirs, files in path.walk():
        for name in [*dirs, *files]:
            stamp(top / name, at)
    stamp(path, at)


def make_base(bazel_root, workspace, number=1):
    """An output base: the 32-hex directory that holds DO_NOT_BUILD_HERE, execroot and external."""
    base = bazel_root / f"{number:032x}"
    (base / "execroot").mkdir(parents=True)
    (base / "external").mkdir()
    (base / "DO_NOT_BUILD_HERE").write_text(f"{workspace}\n")
    return base


def make_checkout(tmp_path, name="checkout", out=("dev-run",)):
    checkout = tmp_path / name
    (checkout / "community").mkdir(parents=True)
    for directory in out:
        (checkout / "out" / directory).mkdir(parents=True)
    return checkout


def state_file():
    return config.state_dir() / f"{CHORE}.json"


def state_json():
    return json.loads(state_file().read_text())


def write_state(units, entries):
    state_file().parent.mkdir(parents=True, exist_ok=True)
    state_file().write_text(
        json.dumps({"version": VERSION, "units": units, "extras": {"checkouts": entries}})
    )


def write_checkouts(entries):
    write_state({}, entries)


def test_dev_run_reaped_per_checkout(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    base = make_base(bazel_root, checkout / "community")
    old = make_dir(checkout / "out" / "dev-run" / "old")
    fresh = make_dir(checkout / "out" / "dev-run" / "fresh")
    assert chore(home, bazel_root, now).returncode == 0
    stamp_tree(fresh, now + 3 * DAY)
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not old.exists() and fresh.exists()
    assert (base / "execroot").is_dir() and (base / "external").is_dir()
    assert (base / "DO_NOT_BUILD_HERE").is_file()


def test_checkout_remembered(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    base = make_base(bazel_root, checkout / "community")
    unit = make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, bazel_root, now).returncode == 0
    assert state_json()["extras"]["checkouts"] == [str(checkout)]
    (base / "DO_NOT_BUILD_HERE").unlink()
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not unit.exists()
    assert state_json()["extras"]["checkouts"] == [str(checkout)]


def test_dropped_checkout_logged(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    make_base(bazel_root, checkout / "community")
    make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, bazel_root, now).returncode == 0
    (checkout / "out" / "dev-run" / "a" / "data").unlink()
    (checkout / "out" / "dev-run" / "a").rmdir()
    (checkout / "out" / "dev-run").rmdir()
    (checkout / "out").rmdir()
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert f"dropped checkout {checkout}" in result.stderr
    assert state_json()["extras"]["checkouts"] == []


def test_walk_up_to_out_dir(home, tmp_path, bazel_root, now):
    outer = make_checkout(tmp_path, "outer")
    inner = outer / "inner"
    (inner / "community" / "deep").mkdir(parents=True)
    (inner / "out" / "dev-data" / "IU" / "system").mkdir(parents=True)
    far = make_dir(outer / "out" / "dev-run" / "far")
    near = make_dir(inner / "out" / "dev-data" / "IU" / "system" / "index")
    make_base(bazel_root, inner / "community" / "deep")
    assert chore(home, bazel_root, now).returncode == 0
    assert state_json()["extras"]["checkouts"] == [str(inner)]
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not near.exists() and far.exists()


def test_walk_up_from_a_workspace_that_no_longer_exists(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    make_base(bazel_root, checkout / "community" / "gone" / "sub")
    unit = make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, bazel_root, now).returncode == 0
    assert chore(home, bazel_root, now + 3 * DAY).returncode == 0
    assert not unit.exists()


@pytest.mark.parametrize("name", ["LocalHistory", "fileHistory", "plugins", "log"])
def test_each_skipped_system_name_untouched(home, tmp_path, bazel_root, now, name):
    checkout = make_checkout(tmp_path, out=("dev-data",))
    make_base(bazel_root, checkout / "community")
    system = checkout / "out" / "dev-data" / "IU" / "system"
    kept = make_dir(system / name)
    gone = make_dir(system / "index")
    stamp_tree(kept, now - 30 * DAY)
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 30 * DAY)
    assert result.returncode == 0, result.stderr
    assert kept.exists() and not gone.exists()


def test_config_history_plugins_logs_never_touched(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=("dev-data",))
    make_base(bazel_root, checkout / "community")
    product = checkout / "out" / "dev-data" / "IU"
    settings = make_dir(product / "config" / "options", "ide.xml")
    (product / "config" / "top.xml").write_text("x")
    kept = {name: make_dir(product / "system" / name) for name in ("LocalHistory", "fileHistory")}
    kept |= {name: make_dir(product / "system" / name) for name in ("plugins", "log")}
    gone = make_dir(product / "system" / "index")
    for path in (product / "config", *kept.values()):
        stamp_tree(path, now - 400 * DAY)
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 400 * DAY, {"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    result = chore(home, bazel_root, now + 400 * DAY)
    assert result.returncode == 0, result.stderr
    assert not gone.exists()
    assert settings.exists() and (product / "config" / "top.xml").exists()
    assert all(path.exists() for path in kept.values())
    assert str(product / "config") not in result.stderr
    units = state_json()["units"]
    assert not any(name.startswith(str(product / "config")) for name in units)
    assert not any(name.startswith(str(product / "system" / "log")) for name in units)


def test_tool_caches_reaped(home, jetbrains, now):
    deep = {
        tool: [make_dir(jetbrains / tool / "v1" / "old"), make_dir(jetbrains / tool / "v1" / "new")]
        for tool in ("monorepo-tools", "analyzer")
    }
    flat = [make_dir(jetbrains / tool / "entry") for tool in ("monorepo-bazelisk", "java-cmd")]
    flat.append(make_dir(jetbrains / "Qodana" / "entry"))
    assert chore(home, None, now).returncode == 0
    for old, new in deep.values():
        stamp_tree(new, now + 3 * DAY)
    result = chore(home, None, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    for tool, (old, new) in deep.items():
        assert not old.exists() and new.exists()
        assert (jetbrains / tool / "v1").is_dir()
    assert not any(path.exists() for path in flat)


@pytest.mark.parametrize(
    "tool", ["monorepo-tools", "analyzer", "monorepo-bazelisk", "java-cmd", "Qodana"]
)
def test_symlinked_tool_directory_is_followed(home, tmp_path, jetbrains, now, tool):
    real = tmp_path / "real"
    deep = tool in ("monorepo-tools", "analyzer")
    old = make_dir(real / "v1" / "old") if deep else make_dir(real / "old")
    jetbrains.mkdir(parents=True)
    (jetbrains / tool).symlink_to(real)
    assert chore(home, None, now).returncode == 0
    result = chore(home, None, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not old.exists()
    assert f"{jetbrains / tool} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr
    assert str(old) in state_json()["units"]


def test_symlinked_bazel_root_is_followed_and_symlinks_below_it_are_skipped(
    home, tmp_path, bazel_root, now
):
    real = tmp_path / "real-bazel"
    checkout = make_checkout(tmp_path, out=("dev-data", "dev-run"))
    make_base(real, checkout / "community")
    old = make_dir(checkout / "out" / "dev-run" / "old")
    linked = make_dir(tmp_path / "elsewhere" / "IU" / "system" / "x")
    product = checkout / "out" / "dev-data" / "linked-product"
    product.symlink_to(tmp_path / "elsewhere" / "IU")
    bazel_root.symlink_to(real)
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert not old.exists() and linked.exists()
    assert f"{bazel_root} resolves to {real}" in result.stderr
    assert result.stderr.count(f"{product} is a symlink, so the chore skips it") == 1
    assert state_json()["extras"]["checkouts"] == [str(checkout)]


def test_default_bazel_root_is_monorepo_bazel(home, tmp_path, jetbrains, now):
    checkout = make_checkout(tmp_path)
    make_base(jetbrains / "MonorepoBazel", checkout / "community")
    unit = make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, None, now).returncode == 0
    assert chore(home, None, now + 3 * DAY).returncode == 0
    assert not unit.exists()


def test_relative_bazel_root_is_an_error(home, now):
    result = run_chore(CHORE, home, {"chores": {CHORE: {"bazel-root": "rel"}}}, simulate_now(now))
    assert result.returncode == 1
    assert "'bazel-root' must be an absolute path" in result.stderr


def test_missing_workspace_file_is_debug_not_error(home, tmp_path, bazel_root, now):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert f"DEBUG: {base / 'DO_NOT_BUILD_HERE'} is missing" in result.stderr
    assert "WARNING" not in result.stderr and "ERROR" not in result.stderr


@pytest.mark.parametrize("kind", ["directory", "mode-000"])
def test_unreadable_workspace_file_is_warning_not_error(home, tmp_path, bazel_root, now, kind):
    base = bazel_root / f"{1:032x}"
    file = base / "DO_NOT_BUILD_HERE"
    if kind == "directory":
        file.mkdir(parents=True)
        message = "is not a regular file"
    else:
        base.mkdir(parents=True)
        file.write_text(str(tmp_path))
        file.chmod(0)
        message = "cannot be read"
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert f"WARNING: {file} {message}" in result.stderr
    assert "ERROR" not in result.stderr


@pytest.mark.parametrize("text", ["", "  \n", "relative/path"])
def test_relative_or_empty_workspace_is_no_workspace(home, tmp_path, bazel_root, now, text):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    (base / "DO_NOT_BUILD_HERE").write_text(text)
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "names no workspace" in result.stderr
    assert not state_json()["extras"]["checkouts"]


def test_non_hex_directories_are_ignored(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    for name in ("install", "A" * 32, "0" * 31):
        base = bazel_root / name
        base.mkdir(parents=True)
        (base / "DO_NOT_BUILD_HERE").write_text(str(checkout / "community"))
    assert chore(home, bazel_root, now).returncode == 0
    assert state_json()["extras"]["checkouts"] == []


def test_symlinked_out_directories_are_never_walked(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=())
    make_base(bazel_root, checkout / "community")
    target = make_dir(tmp_path / "target" / "old")
    deep = make_dir(tmp_path / "target" / "IU" / "system" / "x")
    (checkout / "out").mkdir()
    (checkout / "out" / "dev-run").symlink_to(tmp_path / "target")
    (checkout / "out" / "dev-data").symlink_to(tmp_path / "target")
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert target.exists() and deep.exists()
    assert "is a symlink, so the chore skips it" in result.stderr


def test_symlinked_out_is_refused(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=())
    make_base(bazel_root, checkout / "community")
    target = make_dir(tmp_path / "target" / "dev-run" / "old")
    (checkout / "out").symlink_to(tmp_path / "target")
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert target.exists() and f"{checkout / 'out'} is a symlink" in result.stderr


def test_remembered_checkout_that_became_a_symlink_is_skipped(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    make_base(bazel_root, checkout / "community")
    unit = make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, bazel_root, now).returncode == 0
    moved = tmp_path / "moved"
    (checkout / "out" / "dev-run").rename(moved)
    (checkout / "out" / "dev-run").symlink_to(moved)
    result = chore(home, None, now + 3 * DAY)  # the default bazel root does not exist
    assert result.returncode == 0, result.stderr
    assert (moved / "a").exists() and unit.exists()
    assert "is a symlink, so the chore skips it" in result.stderr


def test_symlinked_product_and_system_are_never_walked(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=("dev-data",))
    make_base(bazel_root, checkout / "community")
    data = checkout / "out" / "dev-data"
    elsewhere = make_dir(tmp_path / "elsewhere" / "IU" / "system" / "x")
    (data / "linked-product").symlink_to(tmp_path / "elsewhere" / "IU")
    real = data / "IU"
    real.mkdir()
    other = make_dir(tmp_path / "other" / "old")
    (real / "system").symlink_to(tmp_path / "other")
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert elsewhere.exists() and other.exists()


def test_symlinked_product_and_system_warn_once_per_run(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=("dev-data", "dev-run"))
    make_base(bazel_root, checkout / "community")
    make_base(bazel_root, checkout / "community" / "..", 2)  # the same checkout, found twice
    data = checkout / "out" / "dev-data"
    make_dir(tmp_path / "elsewhere" / "IU" / "system" / "x")
    product_link = data / "linked-product"
    product_link.symlink_to(tmp_path / "elsewhere" / "IU")
    file_link = data / "linked-file"  # a symlink that does not point to a directory
    file_link.symlink_to(tmp_path / "missing")
    (data / "IU").mkdir()
    system_link = data / "IU" / "system"
    system_link.symlink_to(tmp_path / "other")
    for at in (now, now + 3 * DAY):
        result = chore(home, bazel_root, at)
        assert result.returncode == 0, result.stderr
        for link in (product_link, file_link, system_link):
            assert result.stderr.count(f"{link} is a symlink, so the chore skips it") == 1, (
                link,
                result.stderr,
            )


def test_jetbrains_monorepo_dry_run_changes_nothing(home, tmp_path, bazel_root, jetbrains, now):
    first = make_checkout(tmp_path, "first")
    make_base(bazel_root, first / "community")
    unit = make_dir(first / "out" / "dev-run" / "a")
    tool = make_dir(jetbrains / "Qodana" / "entry")
    second = make_checkout(tmp_path, "second")  # a checkout that the state does not know yet
    make_base(bazel_root, second / "community", 2)
    write_state({str(unit): now - 100 * DAY, str(tool): now - 100 * DAY}, [str(first)])
    for path in (unit, tool):
        read_tree(path)
    before = state_file().read_text()
    trees = [home, first, second, bazel_root]
    snapshots = [snapshot(tree) for tree in trees]
    result = chore(home, bazel_root, now + 3 * DAY, {"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("would delete") == 2, result.stderr
    assert state_file().read_text() == before
    assert state_json()["extras"]["checkouts"] == [str(first)]
    assert [snapshot(tree) for tree in trees] == snapshots


# lstat errors =====


@pytest.fixture
def unsearchable():
    """chmod 0 on a directory, undone at the end of the test."""
    changed = []

    def lock(path):
        path.chmod(0)
        changed.append(path)

    yield lock
    for path in changed:
        path.chmod(0o755)


def test_remembered_checkout_with_an_unsearchable_out_stays_remembered(
    home, tmp_path, bazel_root, now, unsearchable
):
    checkout = make_checkout(tmp_path)
    make_dir(checkout / "out" / "dev-run" / "a")
    write_checkouts([str(checkout)])
    unsearchable(checkout / "out")
    result = chore(home, bazel_root, now)
    assert result.returncode == 1
    assert str(checkout / "out" / "dev-run") in result.stderr
    assert "dropped checkout" not in result.stderr
    assert state_json()["extras"]["checkouts"] == [str(checkout)]


def test_checkout_found_through_a_base_with_an_unsearchable_out_is_an_error(
    home, tmp_path, bazel_root, now, unsearchable
):
    checkout = make_checkout(tmp_path)
    make_base(bazel_root, checkout / "community")
    unsearchable(checkout / "out")
    result = chore(home, bazel_root, now)
    assert result.returncode == 1
    assert result.stderr.count("ERROR:") == 1, result.stderr
    assert str(checkout / "out" / "dev-run") in result.stderr
    assert "Traceback" not in result.stderr


def test_unsearchable_product_directory_is_an_error_and_keeps_the_checkout(
    home, tmp_path, bazel_root, now, unsearchable
):
    checkout = make_checkout(tmp_path, out=("dev-data",))
    (checkout / "out" / "dev-data" / "IU").mkdir()
    write_checkouts([str(checkout)])
    unsearchable(checkout / "out" / "dev-data" / "IU")
    result = chore(home, bazel_root, now)
    assert result.returncode == 1
    assert str(checkout / "out" / "dev-data" / "IU" / "system") in result.stderr
    assert state_json()["extras"]["checkouts"] == [str(checkout)]


def test_symlinked_dev_data_is_never_walked(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=())
    make_base(bazel_root, checkout / "community")
    target = make_dir(tmp_path / "target" / "IU" / "system" / "x")
    (checkout / "out").mkdir()
    (checkout / "out" / "dev-data").symlink_to(tmp_path / "target")
    assert chore(home, bazel_root, now).returncode == 0
    result = chore(home, bazel_root, now + 3 * DAY)
    assert result.returncode == 0, result.stderr
    assert target.exists()


def test_symlink_warning_is_logged_once(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path, out=("dev-data",))
    make_base(bazel_root, checkout / "community")
    (checkout / "out" / "dev-run").symlink_to(tmp_path)
    result = chore(home, bazel_root, now)
    assert result.stderr.count(f"{checkout / 'out' / 'dev-run'} is a symlink") == 1


def test_checkouts_are_deduplicated_by_real_path(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(checkout)
    make_base(bazel_root, checkout / "community")
    make_base(bazel_root, checkout / "community" / "..", 2)
    make_base(bazel_root, alias / "community", 3)
    unit = make_dir(checkout / "out" / "dev-run" / "a")
    assert chore(home, bazel_root, now).returncode == 0
    assert state_json()["extras"]["checkouts"] == [str(checkout.resolve())]
    assert list(state_json()["units"]) == [str(unit.resolve())]


@pytest.mark.parametrize("dry", [False, True])
def test_workspace_file_atime_is_kept(home, tmp_path, bazel_root, now, dry):
    checkout = make_checkout(tmp_path)
    file = make_base(bazel_root, checkout / "community") / "DO_NOT_BUILD_HERE"
    os.utime(file, ns=(1_000_000_000_000_000_000, 1_500_000_000_000_000_000))
    before = os.stat(file).st_atime_ns
    env = {"HOUSEKEEPING_DRY_RUN": "1"} if dry else None
    assert chore(home, bazel_root, now, env).returncode == 0
    assert os.stat(file).st_atime_ns == before


def test_workspace_fifo_does_not_hang(home, tmp_path, bazel_root, now):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    os.mkfifo(base / "DO_NOT_BUILD_HERE")
    result = chore(home, bazel_root, now)  # run_chore bounds the run, so a hang fails
    assert result.returncode == 0, result.stderr
    assert "is not a regular file" in result.stderr


def test_workspace_device_symlink_is_not_read(home, tmp_path, bazel_root, now):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    (base / "DO_NOT_BUILD_HERE").symlink_to("/dev/zero")
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "is not a regular file" in result.stderr


BAD_CHECKOUTS = [
    "/tmp/a\u0000b",
    "/tmp/" + chr(0xD800) + "x",  # no UTF-8 encoding, so no path
    "/tmp/" + chr(0xDC80) + "x",  # a surrogate escape: a legal path of raw bytes
    "",
    "relative/path",
]


@pytest.mark.parametrize("bad", BAD_CHECKOUTS)
def test_bad_remembered_checkout_is_dropped(home, tmp_path, bazel_root, now, bad):
    checkout = make_checkout(tmp_path)
    make_dir(checkout / "out" / "dev-run" / "a")
    write_checkouts([bad, str(checkout)])
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert state_json()["extras"]["checkouts"] == [str(checkout)]
    assert chore(home, bazel_root, now + 3 * DAY).returncode == 0


@pytest.mark.parametrize("bad", [item for item in BAD_CHECKOUTS if "\udc80" not in item])
def test_bad_remembered_checkout_is_warned_about(home, bazel_root, now, bad):
    write_checkouts([bad])
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert f"WARNING: dropped checkout {bad!r}: it is no valid absolute path" in result.stderr


@pytest.mark.parametrize("saved", ["text", [1], [None], {"a": 1}, 5])
def test_remembered_checkouts_of_a_bad_shape_are_forgotten(home, bazel_root, now, saved):
    state_file().parent.mkdir(parents=True, exist_ok=True)
    state_file().write_text(
        json.dumps({"version": VERSION, "units": {}, "extras": {"checkouts": saved}})
    )
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "have an invalid shape" in result.stderr
    assert state_json()["extras"]["checkouts"] == []


def test_workspace_file_over_the_limit_is_not_read(home, tmp_path, bazel_root, now):
    checkout = make_checkout(tmp_path)
    base = make_base(bazel_root, checkout / "community")
    (base / "DO_NOT_BUILD_HERE").write_text(str(checkout / "community") + " " * (1024 * 1024))
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "is larger than 1048576 bytes" in result.stderr
    assert state_json()["extras"]["checkouts"] == []


def test_workspace_file_with_a_nul_names_no_workspace(home, tmp_path, bazel_root, now):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    (base / "DO_NOT_BUILD_HERE").write_bytes(b"/tmp/a\x00b")
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stderr
    assert state_json()["extras"]["checkouts"] == []


def garbage_workspace(tmp_path, kind):
    """A workspace text whose lstat fails with ENAMETOOLONG or ELOOP."""
    if kind == "too-long":
        return str(tmp_path / ("a" * 300) / "community")
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    return str(tmp_path / "loop" / "community")


@pytest.mark.parametrize("kind", ["too-long", "symlink-loop"])
def test_workspace_that_the_os_cannot_look_up_is_no_checkout(home, tmp_path, bazel_root, now, kind):
    base = bazel_root / f"{1:032x}"
    base.mkdir(parents=True)
    (base / "DO_NOT_BUILD_HERE").write_text(garbage_workspace(tmp_path, kind))
    result = chore(home, bazel_root, now)
    assert result.returncode == 0, result.stderr
    assert "ERROR" not in result.stderr and "Traceback" not in result.stderr
    assert "DEBUG:" in result.stderr and "names no usable workspace" in result.stderr
    assert state_json()["extras"]["checkouts"] == []


def test_a_bad_bazel_root_still_cleans_the_remembered_checkouts(home, tmp_path, bazel_root, now):
    """The Bazel root only finds new checkouts. A bad one stops that search, and nothing else."""
    checkout = make_checkout(tmp_path)
    unit = make_dir(checkout / "out" / "dev-run" / "old")
    write_checkouts([str(checkout)])
    bazel_root.write_text("x")
    for night in (now, now + 3 * DAY):
        result = chore(home, bazel_root, night)
        assert result.returncode == 1, result.stderr
        assert f"{bazel_root} is not a directory" in result.stderr
        assert "Traceback" not in result.stderr, result.stderr
    assert not unit.exists()
    assert state_json()["extras"]["checkouts"] == [str(checkout)]
