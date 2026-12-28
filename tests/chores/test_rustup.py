import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace

import pytest
from conftest import (
    CHORES,
    SYSTEM_PATH,
    Answer,
    deny_unlink,
    fake_tool,
    home_env,
    refuse,
    run_chore,
    simulate_now,
    stamp,
)
from hookfixtures import put, snapshot, without

from housekeeping import config as housekeeping_config
from housekeeping import platform
from housekeeping.errors import Errors
from housekeeping.names import TRASH_NAME
from housekeeping.platform import InUse
from housekeeping.state import VERSION
from housekeeping.trash import Vanished
from housekeeping.units import Guard

DAY = 86400
HOST = "aarch64-apple-darwin"  # only the shape matters: rustup reads the name, not the host
DEFAULT = f"stable-{HOST}"
OLD = f"nightly-2025-01-01-{HOST}"
OTHER = f"1.80.0-{HOST}"
MANIFEST = "multirust-channel-manifest.toml"
NO_DEFAULT = "error: no default toolchain is configured"


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


@pytest.fixture
def root(tmp_path):
    return tmp_path / "rustup-root"


def target_of(name):
    """The target part of a dist name: what follows the channel and the optional date. None for
    a name that is not a dist name."""
    channel = r"(?:stable|beta|nightly|\d+\.\d+(?:\.\d+)?(?:-beta(?:\.\d+)?)?)"
    found = re.fullmatch(rf"{channel}(?:-\d{{4}}-\d{{2}}-\d{{2}})?-(.+)", name)
    return found and found[1]


def manifest_text(*targets):
    """A v2 channel manifest in which the `rust` package has the given targets.

    The target keys are quoted: a target such as `thumbv8m.main-none-eabihf` has a dot.
    """
    lines = ['manifest-version = "2"', 'date = "2025-01-01"', "", "[pkg.rust]", 'version = "1"']
    for target in targets:
        lines += ["", f'[pkg.rust.target."{target}"]', "available = true"]
    return "\n".join(lines) + "\n"


def toolchain(root, name, *, hash=True, manifest=True):
    """A toolchain directory with a file in it. By default it has its update hash and the
    channel manifest that rustup writes for each toolchain that it installs, listing the target
    of its name. `manifest` can also be the text of the manifest."""
    path = put(root, "toolchains", name, "bin", "rustc").parent.parent
    if manifest is True:
        manifest = manifest_text(*filter(None, [target_of(name)]))
    if manifest is not False:
        put(path, "lib", "rustlib", MANIFEST).write_text(manifest)
    if hash:
        put(root, "update-hashes", name)
    return path


def rustup_answering(tmp_path, answer):
    """A rustup whose `default` command gives `answer`."""
    return fake_tool(tmp_path / "bin" / "rustup", {("default",): answer})


def with_default(tmp_path, name=DEFAULT):
    return rustup_answering(tmp_path, Answer(f"{name} (default)\n"))


def without_default(tmp_path):
    return rustup_answering(tmp_path, Answer(stderr=NO_DEFAULT + "\n", code=1))


def chore(home, at, exe, root=None, env=None):
    section = {"executable": str(exe)}
    if root is not None:
        section["root"] = str(root)
    return run_chore(
        "rustup", home, {"chores": {"rustup": section}}, {**simulate_now(at), **(env or {})}
    )


def nights(home, now, exe, root=None, env=None):
    """Two nights, 3 days apart. The second one may delete. Return the second result."""
    first = chore(home, now, exe, root, env)
    assert first.returncode == 0, first.stderr
    return chore(home, now + 3 * DAY, exe, root, env)


def names(root):
    return sorted(p.name for p in (root / "toolchains").iterdir())


def hashes(root):
    return sorted(p.name for p in (root / "update-hashes").iterdir())


# Fake rustup -----


def test_rustup_default_and_links_kept(home, tmp_path, root, now):
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    target = put(tmp_path, "linked", "lib", "file").parent.parent
    link = root / "toolchains" / OTHER
    link.symlink_to(target)
    esp = toolchain(root, "esp")
    fake = with_default(tmp_path)
    result = nights(home, now, fake.path, root)
    assert result.returncode == 0, result.stderr
    assert names(root) == sorted([DEFAULT, OTHER, "esp"])
    assert hashes(root) == sorted([DEFAULT, "esp"])
    assert (target / "lib" / "file").exists() and esp.exists()
    assert result.stderr.count(f"{link} is a symlink") == 1
    assert {call.args for call in fake.calls} == {("default",)}
    assert {call.env["RUSTUP_HOME"] for call in fake.calls} == {str(root)}


@pytest.mark.parametrize(
    "name",
    [
        "esp",
        "stable",
        "nightly-x",
        f"stable-{HOST[:-7]}",  # no full triple
        f"custom-{HOST}",
        f"1-{HOST}",
        f"stable-2025-1-1-{HOST}",
        f"nightly-2025-01-01x-{HOST}",
        "stable-1-1-x",
        # They match the shape of a dist name, but their target is not one of rustup's.
        "nightly-my-custom-build",
        "1.80-foo-bar-baz",
        "stable-my-fork-build",
        f"stable-{HOST}-extra",
        "stable-foo-apple-darwin",
        "stable-aarch64-apple",
        "stable-aarch64-apple-darwin-gnu-gnu",
        "1.80.0.1-aarch64-apple-darwin",
        "1.80-gamma-aarch64-apple-darwin",
    ],
)
def test_rustup_custom_toolchain_kept(home, tmp_path, root, now, name):
    custom = toolchain(root, name, manifest=manifest_text(HOST))
    toolchain(root, OLD)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert custom.exists() and (root / "update-hashes" / name).exists()
    assert names(root) == sorted([name])


@pytest.mark.parametrize("name", [DEFAULT, f"beta-{HOST}", OTHER, f"1.80-{HOST}", OLD,
                                  "stable-x86_64-unknown-linux-gnu", "stable-x86_64-pc-windows-gnullvm",
                                  "stable-x86_64-pc-windows-msvc", "stable-wasm32-wasip1",
                                  "stable-thumbv8m.main-none-eabihf", "1.80-beta.1-i686-pc-windows-gnu",
                                  "1.0-x86_64-unknown-linux-gnu", "stable-x86_64-pc-cygwin", "stable-x86_64-unknown-freebsd",
                                  "stable-x86_64-unknown-redox", "nightly-2025-01-01-riscv64gc-unknown-linux-musl"])  # fmt: skip
def test_rustup_dist_names_are_units(home, tmp_path, root, now, name):
    toolchain(root, name)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


@pytest.mark.parametrize(
    "name",
    [
        "stable-newarch-brandnew-os",  # a target that rustup 1.29.1 does not know
        "nightly-2025-01-01-aarch64-apple-darwin-newenv",
        "1.80-beta.1-riscv128-unknown-linux-gnu",
    ],
)
def test_rustup_target_that_the_manifest_lists_is_a_unit(home, tmp_path, root, now, name):
    toolchain(root, name)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


@pytest.mark.posix  # Windows refuses `*` in a name
def test_rustup_wildcard_target_kept(home, tmp_path, root, now):
    """`*` is the target of a package for every host. It is no target of a toolchain."""
    unit = toolchain(root, "stable-*", manifest=manifest_text("*"))
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == ["stable-*"]


def test_rustup_target_listed_for_another_package_kept(home, tmp_path, root, now):
    text = manifest_text(HOST).replace("pkg.rust.", "pkg.rust-std.")
    unit = toolchain(root, OLD, manifest=text)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "this is = not [ toml",
        'pkg = "rust"\n',
        '[pkg]\nrust = 1\n',
        '[pkg.rust]\ntarget = "' + HOST + '"\n',
        f'[pkg.rust]\ntarget = ["{HOST}"]\n',
        '[pkg.rust.target]\n"*" = 1\n',
        manifest_text("*"),
        manifest_text(f"{HOST}-x"),
        manifest_text(HOST) + "#" + "x" * (8 * 1024 * 1024),  # lists the target, over the limit
        "a = " + "[" * 200000,
        "a = " + "9" * 5000,
    ],
    ids=[
        "empty", "not toml", "pkg not a table", "rust not a table", "target is a string",
        "target is a list", "target value not a table", "wildcard only", "other target",
        "over the limit", "deeply nested", "5000-digit integer",
    ],
)  # fmt: skip
def test_rustup_unreadable_or_unconvincing_manifest_kept(home, tmp_path, root, now, text):
    unit = toolchain(root, OLD, manifest=text)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


def test_rustup_manifest_read_keeps_its_atime(home, tmp_path, root, now):
    unit = toolchain(root, DEFAULT)
    manifest = unit / "lib" / "rustlib" / MANIFEST
    stamp(manifest, now - 100 * DAY)
    before = os.stat(manifest).st_atime_ns
    result = nights(home, now, with_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and os.stat(manifest).st_atime_ns == before


def test_rustup_dist_name_without_manifest_kept(home, tmp_path, root, now):
    """rustup writes the manifest for each toolchain that it installs. A copy has none."""
    copy = toolchain(root, OLD, manifest=False)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert copy.exists() and hashes(root) == [OLD]


@pytest.mark.parametrize("kind", ["symlink", "directory", "dangling symlink"])
def test_rustup_manifest_that_is_not_a_regular_file_kept(home, tmp_path, root, now, kind):
    unit = toolchain(root, OLD, manifest=False)
    manifest = unit / "lib" / "rustlib" / MANIFEST
    manifest.parent.mkdir(parents=True)
    if kind == "directory":
        manifest.mkdir()
    elif kind == "symlink":
        manifest.symlink_to(put(tmp_path, "elsewhere", MANIFEST))
    else:
        manifest.symlink_to(tmp_path / "gone")
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


@pytest.mark.parametrize("link", ["lib", "rustlib"])
def test_rustup_manifest_behind_a_symlinked_directory_kept(home, tmp_path, root, now, link):
    unit = toolchain(root, OLD, manifest=False)
    real = tmp_path / "real"
    put(real, "lib", "rustlib", MANIFEST)
    if link == "lib":
        (unit / "lib").symlink_to(real / "lib")
    else:
        (unit / "lib").mkdir()
        (unit / "lib" / "rustlib").symlink_to(real / "lib" / "rustlib")
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and (real / "lib" / "rustlib" / MANIFEST).exists()


@pytest.mark.parametrize(
    ("stdout", "stderr", "code"),
    [
        ("", "boom\n", 2),
        ("", "error: something else\n", 1),
        ("", NO_DEFAULT + "\n", 2),
        ("", "", 0),
        (f"{DEFAULT} (default)\n{OTHER}\n", "", 0),
        (f"gone-{HOST} (default)\n", "", 0),  # names a toolchain without a directory
        ("../x (default)\n", "", 0),
    ],
)
def test_rustup_unreadable_default_deletes_nothing(home, tmp_path, root, now, stdout, stderr, code):
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    exe = rustup_answering(tmp_path, Answer(stdout, stderr, code)).path
    for at in (now, now + 3 * DAY, now + 6 * DAY):
        assert chore(home, at, exe, root).returncode == 1
    assert names(root) == sorted([DEFAULT, OLD]) and hashes(root) == sorted([DEFAULT, OLD])


def test_rustup_missing_tool_deletes_nothing(home, tmp_path, root, now):
    toolchain(root, OLD)
    for at in (now, now + 3 * DAY):
        assert chore(home, at, tmp_path / "nope", root).returncode == 1
    assert names(root) == [OLD]


def test_rustup_no_default_configured_is_not_an_error(home, tmp_path, root, now):
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


def test_rustup_idle_toolchain_removed(home, tmp_path, root, now):
    old = toolchain(root, OLD)
    used = toolchain(root, OTHER)
    exe = without_default(tmp_path).path
    first = chore(home, now, exe, root)
    assert first.returncode == 0, first.stderr
    assert old.exists() and used.exists()
    stamp(used / "bin" / "rustc", now + 3 * DAY)  # a use after the first night
    result = chore(home, now + 3 * DAY, exe, root)
    assert result.returncode == 0, result.stderr
    assert not old.exists() and used.exists()
    assert hashes(root) == [OTHER]
    assert (root / "toolchains").is_dir() and (root / "update-hashes").is_dir()


def test_rustup_no_candidate_runs_no_rustup(home, tmp_path, root, now):
    toolchain(root, "esp")
    link = root / "toolchains" / DEFAULT
    link.symlink_to(tmp_path)
    fake = with_default(tmp_path)
    result = nights(home, now, fake.path, root)
    assert result.returncode == 0, result.stderr
    assert fake.calls == []


def test_rustup_missing_root_or_toolchains_is_no_error(home, tmp_path, root, now):
    fake = with_default(tmp_path)
    assert nights(home, now, fake.path, root).returncode == 0
    root.mkdir()
    assert nights(home, now, fake.path, root).returncode == 0
    assert fake.calls == [] and list(root.iterdir()) == []


def test_rustup_symlinked_root_is_followed(home, tmp_path, root, now):
    real = tmp_path / "real"
    toolchain(real, OLD)
    toolchain(real, OTHER)
    linked = real / "toolchains" / f"nightly-2025-02-02-{HOST}"
    linked.symlink_to(tmp_path)
    root.symlink_to(real)
    fake = with_default(tmp_path, OTHER)
    result = nights(home, now, fake.path, root)
    assert result.returncode == 0, result.stderr
    assert not (real / "toolchains" / OLD).exists() and not (real / "update-hashes" / OLD).exists()
    assert (real / "toolchains" / OTHER).exists()  # the default toolchain stays
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count("is a symlink, so") == 1  # a symlink below the root
    assert result.stderr.count(f"{linked} is a symlink") == 1
    assert {call.env["RUSTUP_HOME"] for call in fake.calls} == {str(real)}


@pytest.mark.parametrize("what", ["toolchains", "update-hashes"])
def test_rustup_symlinked_directory_skipped_and_warned_once(home, tmp_path, root, now, what):
    real = tmp_path / "real"
    toolchain(real, OLD)
    root.mkdir()
    link = root / what
    link.symlink_to(real / what)
    if what == "update-hashes":
        toolchain(root, OLD, hash=False)
    else:
        put(root, "update-hashes", OLD)
    result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert (real / "toolchains" / OLD).exists() and (real / "update-hashes" / OLD).exists()
    assert (root / "toolchains" / OLD).exists()
    assert result.stderr.count(f"{link} is a symlink") == 1


@pytest.mark.parametrize("source", ["key", "env", "default"])
def test_rustup_root_from_key_env_or_home(home, tmp_path, now, source):
    key, env, default = tmp_path / "key", tmp_path / "env", home / ".rustup"
    stale = {name: toolchain(path, OLD) for name, path in
             {"key": key, "env": env, "default": default}.items()}  # fmt: skip
    fake = without_default(tmp_path)
    kwargs = {
        "key": {"root": key, "env": {"RUSTUP_HOME": str(env)}},
        "env": {"env": {"RUSTUP_HOME": str(env)}},
        "default": {"env": {"RUSTUP_HOME": ""}},  # an empty variable counts as unset
    }[source]
    result = nights(home, now, fake.path, **kwargs)
    assert result.returncode == 0, result.stderr
    assert {name: path.exists() for name, path in stale.items()} == {
        name: name != source for name in stale
    }
    assert {call.env["RUSTUP_HOME"] for call in fake.calls} == {
        str({"key": key, "env": env, "default": default}[source])
    }


@pytest.mark.parametrize("env", [{"RUSTUP_HOME": "relative"}, {"RUSTUP_HOME": "~/x"}])
def test_rustup_relative_root_is_an_error(home, tmp_path, now, env):
    assert chore(home, now, without_default(tmp_path).path, env=env).returncode == 1
    assert chore(home, now, without_default(tmp_path).path, root="relative").returncode == 1


# In-process: the callback -----


def load_chore():
    spec = importlib.util.spec_from_file_location("rustup_chore", CHORES / "rustup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rustup_hash_moves_before_the_toolchain(root, monkeypatch):
    """A crash between the two must not leave a hash without its toolchain."""
    unit = toolchain(root, OLD)
    moved, real = [], platform.move
    monkeypatch.setattr(platform, "move", lambda src, dst: (moved.append(src), real(src, dst)))
    assert load_chore().remove_toolchain(_Ctx(), root, unit) is True
    assert moved == [root / "update-hashes" / OLD, unit]
    assert names(root) == [] and hashes(root) == []


REFUSALS = [PermissionError(errno.EACCES, "denied"), InUse(errno.EBUSY, "in use")]


@pytest.mark.parametrize("error", REFUSALS, ids=["denied", "in use"])
def test_rustup_toolchain_that_cannot_move_keeps_its_hash(root, monkeypatch, error):
    unit = toolchain(root, OLD)
    (root / "update-hashes" / OLD).write_text("the hash")
    refuse(monkeypatch, unit, error)
    with pytest.raises(type(error)):
        load_chore().remove_toolchain(_Ctx(), root, unit)
    assert (unit / "bin" / "rustc").exists()
    assert (root / "update-hashes" / OLD).read_text() == "the hash"


@pytest.mark.windows
def test_rustup_open_data_file_keeps_the_toolchain_and_its_hash(home, tmp_path, root, now):
    unit = toolchain(root, OLD)
    with open(unit / "bin" / "rustc"):
        result = nights(home, now, without_default(tmp_path).path, root)
    assert result.returncode == 0, result.stderr
    assert f"kept {unit}: in use" in result.stderr
    assert names(root) == [OLD] and hashes(root) == [OLD]


@pytest.mark.parametrize(
    ("error", "code"),
    [(REFUSALS[0], 1), (REFUSALS[1], 0), (OSError(errno.EXDEV, "cross-device"), 1)],
    ids=["denied", "in use", "no trash dir"],
)
def test_rustup_toolchain_that_stays_without_its_hash_is_not_logged_as_deleted(
    home, tmp_path, root, now, monkeypatch, capsys, error, code
):
    """rustup wrote the hash again meanwhile, so the old one cannot go back."""
    unit = toolchain(root, OLD)
    hash_file = root / "update-hashes" / OLD
    first = chore(home, now, without_default(tmp_path).path, root)  # also writes the config
    assert first.returncode == 0, first.stderr
    refuse(monkeypatch, unit, error, before=lambda: hash_file.write_text("new"))
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(now + 3 * DAY))
    with pytest.raises(SystemExit) as stop:
        load_chore().main()
    log = capsys.readouterr().err
    assert stop.value.code == code, log
    assert (unit / "bin" / "rustc").exists() and hash_file.read_text() == "new"
    assert "deleted" not in log and "in 0 units" in log
    assert f"{hash_file} cannot move back" in log
    if isinstance(error, InUse):
        assert f"kept {unit}: in use" in log
    else:
        assert ("no trash dir" if error.errno == errno.EXDEV else "denied") in log


def test_rustup_trash_entry_that_stays_is_an_error_also_when_the_toolchain_is_in_use(
    home, tmp_path, root, now, monkeypatch, capsys
):
    unit = toolchain(root, OLD)
    hash_file = root / "update-hashes" / OLD
    first = chore(home, now, without_default(tmp_path).path, root)  # also writes the config
    assert first.returncode == 0, first.stderr

    def undeletable():
        [entry] = (housekeeping_config.state_dir() / "trash" / TRASH_NAME).iterdir()
        deny_unlink(monkeypatch, root, entry.name)
        hash_file.write_text("new")

    refuse(monkeypatch, unit, InUse(errno.EBUSY, "in use"), before=undeletable)
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(now + 3 * DAY))
    with pytest.raises(SystemExit) as stop:
        load_chore().main()
    log = capsys.readouterr().err
    assert stop.value.code == 1, log
    assert "1 errors" in log and "ERROR" in log and f"kept {unit}: in use" in log
    [error] = [line for line in log.splitlines() if line.startswith("ERROR")]
    assert str(housekeeping_config.state_dir() / "trash") in error and "denied" in error


def test_rustup_toolchain_that_moved_but_stays_in_the_trash_counts_as_deleted(
    home, tmp_path, root, now, monkeypatch, capsys
):
    unit = toolchain(root, OLD)
    first = chore(home, now, without_default(tmp_path).path, root)  # also writes the config
    assert first.returncode == 0, first.stderr
    deny_unlink(monkeypatch, root, "rustc")
    monkeypatch.setattr("housekeeping.reap.used_paths", lambda: frozenset())  # no lsof
    monkeypatch.setenv("HOUSEKEEPING_NOW", str(now + 3 * DAY))
    with pytest.raises(SystemExit) as stop:
        load_chore().main()
    log = capsys.readouterr().err
    assert stop.value.code == 1 and names(root) == [] and hashes(root) == []
    [error] = [line for line in log.splitlines() if line.startswith("ERROR")]
    assert str(housekeeping_config.state_dir() / "trash") in error and "denied" in error
    assert f"deleted {unit}" in log and "only the update hash" not in log


def test_rustup_toolchain_that_vanished_is_not_said_to_lack_a_trash_directory(root, monkeypatch):
    """Its hash moved, but cannot be deleted in the trash."""
    unit = toolchain(root, OLD)
    trash_dir = housekeeping_config.state_dir() / "trash" / TRASH_NAME

    def vanish():
        [entry] = trash_dir.iterdir()
        deny_unlink(monkeypatch, root, entry.name)
        shutil.rmtree(unit)

    gone = FileNotFoundError(errno.ENOENT, "gone", str(unit))
    refuse(monkeypatch, unit, gone, before=vanish)
    with pytest.raises(OSError, match="only the update hash") as caught:
        load_chore().remove_toolchain(_Ctx(), root, unit)
    assert "no trash dir" not in str(caught.value) and "denied" in str(caught.value)


def test_rustup_toolchain_that_vanishes_is_not_a_deleted_one(root, monkeypatch):
    unit = toolchain(root, OLD)
    gone = FileNotFoundError(errno.ENOENT, "gone", str(unit))
    refuse(monkeypatch, unit, gone, before=lambda: shutil.rmtree(unit))
    with pytest.raises(Vanished):
        load_chore().remove_toolchain(_Ctx(), root, unit)


def test_rustup_missing_hash_is_no_error(root):
    unit = toolchain(root, OLD, hash=False)
    chore_module = load_chore()
    assert chore_module.remove_toolchain(_Ctx(), root, unit) is True


def test_rustup_no_trash_dir_keeps_the_toolchain_and_its_hash(root):
    unit = toolchain(root, OLD)
    chore_module = load_chore()
    ctx = _Ctx()
    ctx.config = replace(ctx.config, trash_dirs=())
    result = chore_module.remove_toolchain(ctx, root, unit)
    assert isinstance(result, str) and result
    assert (unit / "bin" / "rustc").exists()
    assert hashes(root) == [OLD]


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_rustup_hash_that_is_no_regular_file_keeps_the_toolchain(root, tmp_path, kind):
    unit = toolchain(root, OLD, hash=False)
    hash_file = root / "update-hashes" / OLD
    hash_file.parent.mkdir()
    if kind == "directory":
        hash_file.mkdir()
    else:
        hash_file.symlink_to(put(tmp_path, "elsewhere"))
    with pytest.raises(OSError, match="not a regular file"):
        load_chore().remove_toolchain(_Ctx(), root, unit)
    assert unit.exists() and os.path.lexists(hash_file)


# Dry run and the real rustup -----


def real_rustup():
    found = shutil.which("rustup")
    assert found, "The rustup tests need the real rustup on PATH."
    return found


def real_env(home, tmp_path, root):
    """The environment for the real rustup: private homes, no `~/.cargo/bin`, no network."""
    return {
        **home_env(home),
        "RUSTUP_HOME": str(root),
        "CARGO_HOME": str(tmp_path / "cargo-home"),
        "PATH": SYSTEM_PATH,
    }


def set_default(root, name):
    """What `rustup default <name>` writes. A real one would download the toolchain."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "settings.toml").write_text(
        f'version = "12"\ndefault_toolchain = "{name}"\nprofile = "default"\n'
    )


@pytest.mark.rustup
def test_rustup_default_real(home, tmp_path, root, now):
    """The chore reads the real output of `rustup default`, with a default and without one."""
    exe = real_rustup()
    env = real_env(home, tmp_path, root)
    root.mkdir()
    version = subprocess.run(
        [exe, "--version"], env=env, check=True, capture_output=True,
        text=True, timeout=60,  # failure bound: a hung rustup fails the test
    ).stdout.strip()  # fmt: skip
    print(version)
    toolchain(root, DEFAULT)
    toolchain(root, OLD)

    # Homebrew's rustup has the default `stable` built in. Any other rustup has none here.
    built_in = subprocess.run(
        [exe, "default"], env=env, check=False, capture_output=True,
        text=True, timeout=60,  # failure bound: a hung rustup fails the test
    )  # fmt: skip
    assert built_in.returncode == 0 or NO_DEFAULT in built_in.stderr, built_in.stderr
    kept = built_in.stdout.split()[:1]  # `stable-<host> (default)`, or nothing
    for name in kept:
        toolchain(root, name)
    without_one = nights(home, now, exe, env=env)
    assert without_one.returncode == 0, without_one.stderr
    assert names(root) == kept  # the others are idle

    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    set_default(root, DEFAULT)
    with_one = nights(home, now + 10 * DAY, exe, env=env)
    assert with_one.returncode == 0, with_one.stderr
    assert names(root) == [DEFAULT]


@pytest.mark.rustup
def test_rustup_dry_run_changes_nothing(home, tmp_path, root, now):
    """The real rustup runs in the dry run. The snapshot comes before any chore run."""
    exe = real_rustup()
    env = real_env(home, tmp_path, root)
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    toolchain(root, "esp")
    set_default(root, DEFAULT)
    state = housekeeping_config.state_dir() / "rustup.json"
    state.parent.mkdir(parents=True)
    old = now - 100 * DAY
    units = {str(root / "toolchains" / name): old for name in (DEFAULT, OLD, "esp")}
    state.write_text(json.dumps({"version": VERSION, "units": units, "extras": {}}))

    def look():
        """The rustup home, the cargo home and the home. rustup reads `settings.toml` and moves its atime."""
        seen = snapshot(root, tmp_path / "cargo-home")
        path = str(root / "settings.toml")
        seen[path] = seen[path][:3]
        return seen, without(home, snapshot(home), ".config", ".local")

    before, state_before = look(), state.read_text()
    result = chore(home, now + 3 * DAY, exe, root, {**env, "HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("would delete") == 1
    assert str(root / "toolchains" / OLD) in result.stderr
    assert look() == before
    assert state.read_text() == state_before


# lstat errors -----


class _Ctx:
    def __init__(self):
        self.config = housekeeping_config.load()
        self.errors = Errors()

    def fail(self, message, path=None):
        self.errors.add(message, path)


def lstat_fails_on(monkeypatch, suffix, error):
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if str(path).endswith(suffix):
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)


ERRORS = [
    OSError(errno.EACCES, "Permission denied"),
    OSError(errno.ELOOP, "Too many levels of symbolic links"),
    OSError(errno.EIO, "Input/output error"),
]


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: errno.errorcode[e.errno])
@pytest.mark.parametrize("suffix", ["rustup-root", "toolchains", "update-hashes"])
def test_rustup_layout_reports_an_lstat_error_and_returns_none(root, monkeypatch, suffix, error):
    toolchain(root, OLD)
    lstat_fails_on(monkeypatch, suffix, error)
    ctx = _Ctx()
    assert load_chore().layout(Guard(ctx), root) is None
    assert len(ctx.errors) == 1 and str(error) in ctx.errors[0] and suffix in ctx.errors[0]


@pytest.mark.parametrize("error", [FileNotFoundError(), NotADirectoryError()])
def test_rustup_layout_without_update_hashes_is_no_error(root, monkeypatch, error):
    toolchain(root, OLD, hash=False)
    lstat_fails_on(monkeypatch, "update-hashes", error)
    ctx = _Ctx()
    assert load_chore().layout(Guard(ctx), root) == root / "toolchains"
    assert ctx.errors == []


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: errno.errorcode[e.errno])
@pytest.mark.parametrize("suffix", ["lib", "rustlib", MANIFEST])
def test_rustup_is_dist_reports_an_lstat_error_and_keeps_the_toolchain(
    root, monkeypatch, suffix, error
):
    unit = toolchain(root, OLD)
    lstat_fails_on(monkeypatch, suffix, error)
    ctx = _Ctx()
    assert load_chore().is_dist(Guard(ctx), unit) is False
    assert len(ctx.errors) == 1 and str(error) in ctx.errors[0] and suffix in ctx.errors[0]


@pytest.mark.parametrize("error", [FileNotFoundError(), NotADirectoryError()])
@pytest.mark.parametrize("suffix", ["lib", "rustlib", MANIFEST])
def test_rustup_is_dist_without_the_manifest_path_is_a_plain_false(
    root, monkeypatch, suffix, error
):
    unit = toolchain(root, OLD)
    lstat_fails_on(monkeypatch, suffix, error)
    ctx = _Ctx()
    assert load_chore().is_dist(Guard(ctx), unit) is False
    assert ctx.errors == []


def test_rustup_default_toolchain_that_cannot_be_looked_up_deletes_nothing(
    root, tmp_path, monkeypatch
):
    """`main` takes a ValueError as the reason to stop."""
    toolchain(root, DEFAULT)
    exe = with_default(tmp_path).path
    lstat_fails_on(monkeypatch, DEFAULT, ERRORS[0])
    with pytest.raises(ValueError, match="default toolchain"):
        load_chore().default_toolchain(exe, root, root / "toolchains")


@pytest.mark.posix  # no search permission
def test_rustup_unsearchable_root_is_reported_not_a_traceback(home, tmp_path, root, now):
    toolchain(root, OLD)
    root.chmod(0o600)
    try:
        result = chore(home, now, with_default(tmp_path).path, root)
    finally:
        root.chmod(0o700)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr and "Permission denied" in result.stderr


@pytest.mark.posix  # no search permission
def test_rustup_unsearchable_toolchain_is_reported_and_kept(home, tmp_path, root, now):
    unit = toolchain(root, OLD)
    (unit / "lib").chmod(0)
    try:
        result = nights_raw(home, now, without_default(tmp_path).path, root)
    finally:
        (unit / "lib").chmod(0o700)
    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert unit.exists() and hashes(root) == [OLD]


def nights_raw(home, now, exe, root):
    """Two nights, 3 days apart, both allowed to fail. Return the second result."""
    chore(home, now, exe, root)
    return chore(home, now + 3 * DAY, exe, root)
