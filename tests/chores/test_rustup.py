import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import textwrap
import time
from dataclasses import replace

import pytest
from conftest import CHORES, home_env, run_chore, simulate_now, stamp
from hookfixtures import put, snapshot, without

from housekeeping import config as housekeeping_config
from housekeeping.errors import Errors
from housekeeping.state import VERSION
from housekeeping.trash import RemoveOutcome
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


def fake_rustup(tmp_path, stdout="", stderr="", code=0):
    """A script that records its arguments in `rustup-args` and `$RUSTUP_HOME` in `rustup-home`."""
    (tmp_path / "rustup-out").write_text(stdout)
    (tmp_path / "rustup-err").write_text(stderr)
    script = tmp_path / "bin" / "rustup"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        printf '%s\\n' "$*" >> '{tmp_path}/rustup-args'
        printf '%s\\n' "$RUSTUP_HOME" >> '{tmp_path}/rustup-home'
        cat '{tmp_path}/rustup-out'
        cat '{tmp_path}/rustup-err' >&2
        exit {code}
        """)
    )
    script.chmod(0o755)
    return script


def with_default(tmp_path, name=DEFAULT):
    return fake_rustup(tmp_path, stdout=f"{name} (default)\n")


def without_default(tmp_path):
    return fake_rustup(tmp_path, stderr=NO_DEFAULT + "\n", code=1)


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


def calls(tmp_path):
    path = tmp_path / "rustup-args"
    return path.read_text().splitlines() if path.exists() else []


def names(root):
    return sorted(p.name for p in (root / "toolchains").iterdir())


def hashes(root):
    return sorted(p.name for p in (root / "update-hashes").iterdir())


# Fake rustup -----


@pytest.mark.posix
def test_rustup_default_and_links_kept(home, tmp_path, root, now):
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    target = put(tmp_path, "linked", "lib", "file").parent.parent
    link = root / "toolchains" / OTHER
    link.symlink_to(target)
    esp = toolchain(root, "esp")
    exe = with_default(tmp_path)
    result = nights(home, now, exe, root)
    assert result.returncode == 0, result.stderr
    assert names(root) == sorted([DEFAULT, OTHER, "esp"])
    assert hashes(root) == sorted([DEFAULT, "esp"])
    assert (target / "lib" / "file").exists() and esp.exists()
    assert result.stderr.count(f"{link} is a symlink") == 1
    assert set(calls(tmp_path)) == {"default"}
    assert set((tmp_path / "rustup-home").read_text().splitlines()) == {str(root)}


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert custom.exists() and (root / "update-hashes" / name).exists()
    assert names(root) == sorted([name])


@pytest.mark.posix
@pytest.mark.parametrize("name", [DEFAULT, f"beta-{HOST}", OTHER, f"1.80-{HOST}", OLD,
                                  "stable-x86_64-unknown-linux-gnu", "stable-x86_64-pc-windows-gnullvm",
                                  "stable-x86_64-pc-windows-msvc", "stable-wasm32-wasip1",
                                  "stable-thumbv8m.main-none-eabihf", "1.80-beta.1-i686-pc-windows-gnu",
                                  "1.0-x86_64-unknown-linux-gnu", "stable-x86_64-pc-cygwin", "stable-x86_64-unknown-freebsd",
                                  "stable-x86_64-unknown-redox", "nightly-2025-01-01-riscv64gc-unknown-linux-musl"])  # fmt: skip
def test_rustup_dist_names_are_units(home, tmp_path, root, now, name):
    toolchain(root, name)
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


@pytest.mark.posix
def test_rustup_wildcard_target_kept(home, tmp_path, root, now):
    """`*` is the target of a package for every host. It is no target of a toolchain."""
    unit = toolchain(root, "stable-*", manifest=manifest_text("*"))
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == ["stable-*"]


@pytest.mark.posix
def test_rustup_target_listed_for_another_package_kept(home, tmp_path, root, now):
    text = manifest_text(HOST).replace("pkg.rust.", "pkg.rust-std.")
    unit = toolchain(root, OLD, manifest=text)
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


@pytest.mark.posix
def test_rustup_manifest_read_keeps_its_atime(home, tmp_path, root, now):
    unit = toolchain(root, DEFAULT)
    manifest = unit / "lib" / "rustlib" / MANIFEST
    stamp(manifest, now - 100 * DAY)
    before = os.stat(manifest).st_atime_ns
    result = nights(home, now, with_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and os.stat(manifest).st_atime_ns == before


@pytest.mark.posix
def test_rustup_dist_name_without_manifest_kept(home, tmp_path, root, now):
    """rustup writes the manifest for each toolchain that it installs. A copy has none."""
    copy = toolchain(root, OLD, manifest=False)
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert copy.exists() and hashes(root) == [OLD]


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and hashes(root) == [OLD]


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert unit.exists() and (real / "lib" / "rustlib" / MANIFEST).exists()


@pytest.mark.posix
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
    exe = fake_rustup(tmp_path, stdout, stderr, code)
    for at in (now, now + 3 * DAY, now + 6 * DAY):
        assert chore(home, at, exe, root).returncode == 1
    assert names(root) == sorted([DEFAULT, OLD]) and hashes(root) == sorted([DEFAULT, OLD])


def test_rustup_missing_tool_deletes_nothing(home, tmp_path, root, now):
    toolchain(root, OLD)
    for at in (now, now + 3 * DAY):
        assert chore(home, at, tmp_path / "nope", root).returncode == 1
    assert names(root) == [OLD]


@pytest.mark.posix
def test_rustup_no_default_configured_is_not_an_error(home, tmp_path, root, now):
    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert names(root) == [] and hashes(root) == []


@pytest.mark.posix
def test_rustup_idle_toolchain_removed(home, tmp_path, root, now):
    old = toolchain(root, OLD)
    used = toolchain(root, OTHER)
    exe = without_default(tmp_path)
    first = chore(home, now, exe, root)
    assert first.returncode == 0, first.stderr
    assert old.exists() and used.exists()
    stamp(used / "bin" / "rustc", now + 3 * DAY)  # a use after the first night
    result = chore(home, now + 3 * DAY, exe, root)
    assert result.returncode == 0, result.stderr
    assert not old.exists() and used.exists()
    assert hashes(root) == [OTHER]
    assert (root / "toolchains").is_dir() and (root / "update-hashes").is_dir()


@pytest.mark.posix
def test_rustup_no_candidate_runs_no_rustup(home, tmp_path, root, now):
    toolchain(root, "esp")
    link = root / "toolchains" / DEFAULT
    link.symlink_to(tmp_path)
    result = nights(home, now, with_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == []


@pytest.mark.posix
def test_rustup_missing_root_or_toolchains_is_no_error(home, tmp_path, root, now):
    exe = with_default(tmp_path)
    assert nights(home, now, exe, root).returncode == 0
    root.mkdir()
    assert nights(home, now, exe, root).returncode == 0
    assert calls(tmp_path) == [] and list(root.iterdir()) == []


@pytest.mark.posix
def test_rustup_symlinked_root_is_followed(home, tmp_path, root, now):
    real = tmp_path / "real"
    toolchain(real, OLD)
    toolchain(real, OTHER)
    linked = real / "toolchains" / f"nightly-2025-02-02-{HOST}"
    linked.symlink_to(tmp_path)
    root.symlink_to(real)
    exe = with_default(tmp_path, OTHER)
    result = nights(home, now, exe, root)
    assert result.returncode == 0, result.stderr
    assert not (real / "toolchains" / OLD).exists() and not (real / "update-hashes" / OLD).exists()
    assert (real / "toolchains" / OTHER).exists()  # the default toolchain stays
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count("is a symlink, so") == 1  # a symlink below the root
    assert result.stderr.count(f"{linked} is a symlink") == 1
    assert set((tmp_path / "rustup-home").read_text().splitlines()) == {str(real)}


@pytest.mark.posix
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
    result = nights(home, now, without_default(tmp_path), root)
    assert result.returncode == 0, result.stderr
    assert (real / "toolchains" / OLD).exists() and (real / "update-hashes" / OLD).exists()
    assert (root / "toolchains" / OLD).exists()
    assert result.stderr.count(f"{link} is a symlink") == 1


@pytest.mark.posix
@pytest.mark.parametrize("source", ["key", "env", "default"])
def test_rustup_root_from_key_env_or_home(home, tmp_path, now, source):
    key, env, default = tmp_path / "key", tmp_path / "env", home / ".rustup"
    stale = {name: toolchain(path, OLD) for name, path in
             {"key": key, "env": env, "default": default}.items()}  # fmt: skip
    exe = without_default(tmp_path)
    kwargs = {
        "key": {"root": key, "env": {"RUSTUP_HOME": str(env)}},
        "env": {"env": {"RUSTUP_HOME": str(env)}},
        "default": {"env": {"RUSTUP_HOME": ""}},  # an empty variable counts as unset
    }[source]
    result = nights(home, now, exe, **kwargs)
    assert result.returncode == 0, result.stderr
    assert {name: path.exists() for name, path in stale.items()} == {
        name: name != source for name in stale
    }
    assert set((tmp_path / "rustup-home").read_text().splitlines()) == {
        str({"key": key, "env": env, "default": default}[source])
    }


@pytest.mark.posix
@pytest.mark.parametrize("env", [{"RUSTUP_HOME": "relative"}, {"RUSTUP_HOME": "~/x"}])
def test_rustup_relative_root_is_an_error(home, tmp_path, now, env):
    assert chore(home, now, without_default(tmp_path), env=env).returncode == 1
    assert chore(home, now, without_default(tmp_path), root="relative").returncode == 1


# In-process: the callback -----


def load_chore():
    spec = importlib.util.spec_from_file_location("rustup_chore", CHORES / "rustup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rustup_hash_removed_before_toolchain(root, monkeypatch):
    unit = toolchain(root, OLD)
    chore_module = load_chore()
    seen = []

    def spy(path, config, *, in_place=True):
        seen.append((path, (root / "update-hashes" / OLD).exists(), in_place))
        return RemoveOutcome((0,), kept=False)

    monkeypatch.setattr(chore_module.trash, "remove", spy)
    assert chore_module.remove_toolchain(housekeeping_config.load(), root, unit) is True
    assert seen == [(unit, False, False)]  # the hash is gone first, and no delete in place


def test_rustup_missing_hash_is_no_error(root):
    unit = toolchain(root, OLD, hash=False)
    chore_module = load_chore()
    assert chore_module.remove_toolchain(housekeeping_config.load(), root, unit) is True


def test_rustup_no_trash_dir_keeps_the_toolchain_whole_without_its_hash(root):
    unit = toolchain(root, OLD)
    chore_module = load_chore()
    config = replace(housekeeping_config.load(), trash_dirs=())
    result = chore_module.remove_toolchain(config, root, unit)
    assert isinstance(result, str) and result
    assert (unit / "bin" / "rustc").exists()
    assert hashes(root) == []


def test_rustup_failed_hash_unlink_keeps_the_toolchain(root, monkeypatch):
    unit = toolchain(root, OLD, hash=False)
    (root / "update-hashes" / OLD).mkdir(parents=True)  # unlink fails on a directory
    chore_module = load_chore()
    called = []
    monkeypatch.setattr(chore_module.trash, "remove", lambda *args, **kw: called.append(1))
    with pytest.raises(OSError):
        chore_module.remove_toolchain(housekeeping_config.load(), root, unit)
    assert called == [] and unit.exists()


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
        "PATH": "/usr/bin:/bin",
    }


def set_default(root, name):
    """What `rustup default <name>` writes. A real one would download the toolchain."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "settings.toml").write_text(
        f'version = "12"\ndefault_toolchain = "{name}"\nprofile = "default"\n'
    )


@pytest.mark.rustup
@pytest.mark.posix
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

    without_one = nights(home, now, exe, env=env)
    assert without_one.returncode == 0, without_one.stderr
    assert names(root) == []  # no default: both are idle

    toolchain(root, DEFAULT)
    toolchain(root, OLD)
    set_default(root, DEFAULT)
    with_one = nights(home, now + 10 * DAY, exe, env=env)
    assert with_one.returncode == 0, with_one.stderr
    assert names(root) == [DEFAULT]


@pytest.mark.rustup
@pytest.mark.posix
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


@pytest.mark.posix
def test_rustup_unsearchable_root_is_reported_not_a_traceback(home, tmp_path, root, now):
    toolchain(root, OLD)
    root.chmod(0o600)
    try:
        result = chore(home, now, with_default(tmp_path), root)
    finally:
        root.chmod(0o700)
    assert result.returncode == 1
    assert "Traceback" not in result.stderr and "Permission denied" in result.stderr


@pytest.mark.posix
def test_rustup_unsearchable_toolchain_is_reported_and_kept(home, tmp_path, root, now):
    unit = toolchain(root, OLD)
    (unit / "lib").chmod(0)
    try:
        result = nights_raw(home, now, without_default(tmp_path), root)
    finally:
        (unit / "lib").chmod(0o700)
    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert unit.exists() and hashes(root) == [OLD]


def nights_raw(home, now, exe, root):
    """Two nights, 3 days apart, both allowed to fail. Return the second result."""
    chore(home, now, exe, root)
    return chore(home, now + 3 * DAY, exe, root)
