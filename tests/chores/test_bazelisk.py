import os
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
from conftest import unlistable
from dirfixtures import (
    chore,
    dry_run_changes_nothing,
    load_chore,
    make_dir,
    make_file,
    state_units,
    two_nights,
)

pytest_plugins = ["dirplugin"]  # the fixtures home, now and held

CHORE = "bazelisk"
DRIVE = os.path.splitdrive(os.path.abspath("/"))[0]  # "" on POSIX. In a table, @ stands for it.


def nights(home, now, *fresh, **kw):
    return two_nights(CHORE, home, now, *fresh, **kw)


@pytest.fixture
def root(home):
    """A bazelisk home that the tests give through BAZELISK_HOME."""
    return home / "bazelisk-home"


def env_of(root):
    return {"BAZELISK_HOME": str(root)}


def test_bazelisk_reaps_idle_and_keeps_fresh(home, root, now):
    downloads = root / "downloads"
    old = make_dir(downloads / "sha256" / "aaa")
    fresh = make_dir(downloads / "sha256" / "bbb")
    old_map = make_dir(downloads / "metadata" / "old-fork")
    old_tmp = make_dir(downloads / "_tmp" / "partial")
    nights(home, now, fresh, env=env_of(root))
    assert not old.exists() and fresh.exists()
    assert not old_map.exists() and not old_tmp.exists()
    for kept in ("sha256", "metadata", "_tmp"):
        assert (downloads / kept).is_dir()


def test_bazelisk_units_are_two_levels_below_downloads(home, root, now):
    downloads = root / "downloads"
    unit = make_dir(downloads / "sha256" / "aaa" / "bin" / "deep")
    file_unit = make_file(downloads / "metadata" / "stray-file")
    stray = make_file(downloads / "stray")
    other = make_file(root / "elsewhere" / "data")
    nights(home, now, env=env_of(root))
    assert not unit.exists() and not file_unit.exists()
    assert stray.exists() and other.exists()
    units = state_units(CHORE)
    assert sorted(units) == sorted(
        [str(downloads / "sha256" / "aaa"), str(downloads / "metadata" / "stray-file")]
    )


def test_symlinked_unit_is_removed_not_followed(home, root, now, tmp_path):
    target = make_dir(tmp_path / "elsewhere")
    (root / "downloads" / "sha256").mkdir(parents=True)
    (root / "downloads" / "sha256" / "link").symlink_to(target)
    nights(home, now, env=env_of(root))
    assert not os.path.lexists(root / "downloads" / "sha256" / "link")
    assert (target / "data").exists()


def test_symlinked_root_is_followed_and_a_symlink_below_it_is_skipped(home, root, now, tmp_path):
    real = tmp_path / "real"
    old = make_dir(real / "downloads" / "sha256" / "old")
    elsewhere = make_dir(tmp_path / "elsewhere" / "x")
    (real / "downloads" / "metadata").symlink_to(tmp_path / "elsewhere")
    root.symlink_to(real)
    result = nights(home, now, env=env_of(root))
    assert root.is_symlink() and not old.exists()
    assert (elsewhere / "data").exists()
    assert result.stderr.count(f"{real / 'downloads' / 'metadata'} is a symlink") == 1
    assert f"{root} resolves to {real}" in result.stderr
    assert str(real / "downloads" / "sha256" / "old") in state_units(CHORE)


@pytest.mark.parametrize("level", ["downloads", "sha256"])
def test_symlinked_directory_is_never_followed(home, root, now, tmp_path, level):
    target = tmp_path / "target"
    make_dir(target / "downloads" / "sha256" / "old")
    link = {"downloads": root / "downloads", "sha256": root / "downloads" / "sha256"}[level]
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to({"downloads": target / "downloads"}.get(level, target / "downloads" / "sha256"))
    result = nights(home, now, env=env_of(root))
    assert link.is_symlink()
    assert len(list(target.rglob("data"))) == 1
    assert result.stderr.count(f"{link} is a symlink") == 1


def test_missing_root_is_no_error(home, root, now):
    result = chore(CHORE, home, now, env=env_of(root))
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


@pytest.mark.posix
def test_unsearchable_root_is_an_error(home, root, now):
    """lstat of `downloads` fails with a permission error: the run reports it and exits 1.

    On Windows, a user passes through a directory without a right to it.
    """
    (root / "downloads").mkdir(parents=True)
    root.chmod(0o600)  # no search permission
    try:
        result = chore(CHORE, home, now, env=env_of(root))
    finally:
        root.chmod(0o700)
    assert result.returncode == 1, result.stderr
    assert str(root / "downloads") in result.stderr
    assert "1 errors" in result.stderr


def test_bazelisk_dry_run_changes_nothing(home, root, now):
    units = [
        make_dir(root / "downloads" / "sha256" / "old"),
        make_dir(root / "downloads" / "metadata" / "fork"),
        make_dir(root / "downloads" / "_tmp" / "partial"),
    ]
    dry_run_changes_nothing(CHORE, home, now, units, env=env_of(root))


# The default root =====


@pytest.mark.macos
def test_default_root_on_macos(home, now):
    old = make_dir(home / "Library" / "Caches" / "bazelisk" / "downloads" / "sha256" / "old")
    nights(home, now)
    assert not old.exists()


@pytest.mark.linux
def test_default_root_on_linux(home, now, tmp_path):
    old = make_dir(home / ".cache" / "bazelisk" / "downloads" / "sha256" / "old")
    xdg_old = make_dir(tmp_path / "xdg" / "bazelisk" / "downloads" / "sha256" / "old")
    nights(home, now)
    assert not old.exists() and xdg_old.exists()
    nights(home, now + 10 * 86400, env={"XDG_CACHE_HOME": str(tmp_path / "xdg")})
    assert not xdg_old.exists()


@pytest.mark.windows
def test_default_root_on_windows(home, now):
    local = home / "AppData" / "Local"
    old = make_dir(local / "bazelisk" / "downloads" / "sha256" / "old")
    nights(home, now)
    assert not old.exists()


@pytest.mark.parametrize("value", [None, ""])
def test_default_root_on_windows_needs_local_app_data(monkeypatch, value):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    if value is not None:
        monkeypatch.setenv("LOCALAPPDATA", value)
    with pytest.raises(ValueError, match="LocalAppData"):
        load_chore(CHORE).default_root("win32")


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_default_root_unit(home, monkeypatch, platform):
    module = load_chore(CHORE)
    base = home / "Library" / "Caches" if platform == "darwin" else home / ".cache"
    assert module.default_root(platform) == base / "bazelisk"


def test_default_root_linux_follows_xdg_cache_home(home, monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert module.default_root("linux") == Path(os.path.abspath("/xdg/bazelisk"))
    assert module.default_root("darwin") == home / "Library" / "Caches" / "bazelisk"
    monkeypatch.setenv("XDG_CACHE_HOME", "")
    assert module.default_root("linux") == home / ".cache" / "bazelisk"


def test_default_root_rejects_a_relative_xdg_cache_home(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    with pytest.raises(ValueError, match="XDG_CACHE_HOME.*relative"):
        module.default_root("linux")


def test_bazelisk_home_variables(home, monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("BAZELISK_HOME", os.path.abspath("/any"))
    monkeypatch.setenv("BAZELISK_HOME_DARWIN", os.path.abspath("/mac"))
    monkeypatch.setenv("BAZELISK_HOME_LINUX", os.path.abspath("/lin"))
    assert module.default_root("darwin") == Path(os.path.abspath("/mac"))
    assert module.default_root("linux") == Path(os.path.abspath("/lin"))
    monkeypatch.delenv("BAZELISK_HOME_LINUX")
    assert module.default_root("linux") == Path(os.path.abspath("/any"))
    monkeypatch.setenv("BAZELISK_HOME_LINUX", "")  # empty counts as not set
    assert module.default_root("linux") == Path(os.path.abspath("/any"))


def test_bazelisk_home_variables_on_windows(home, monkeypatch):
    module = load_chore(CHORE)
    rc(home, f"BAZELISK_HOME_WINDOWS={DRIVE}/file-win\nBAZELISK_HOME_LINUX={DRIVE}/file-lin\n")
    monkeypatch.setenv("BAZELISK_HOME", os.path.abspath("/any"))
    monkeypatch.setenv("BAZELISK_HOME_LINUX", os.path.abspath("/lin"))
    assert module.default_root("win32") == Path(os.path.abspath("/file-win"))
    monkeypatch.setenv("BAZELISK_HOME_WINDOWS", os.path.abspath("/win"))
    assert module.default_root("win32") == Path(os.path.abspath("/win"))
    rc(home, "")
    monkeypatch.setenv("BAZELISK_HOME_WINDOWS", "")  # empty counts as not set
    assert module.default_root("win32") == Path(os.path.abspath("/any"))


@pytest.mark.windows
@pytest.mark.parametrize(("value", "folder"), [("given", "given"), ("", "home"), (None, "home")])
def test_a_tilde_on_windows_is_home_before_userprofile(home, monkeypatch, value, folder):
    monkeypatch.delenv("HOME")
    if value is not None:
        monkeypatch.setenv("HOME", value and str(home.parent / value))
    monkeypatch.setenv("BAZELISK_HOME", "~/x")
    assert load_chore(CHORE).default_root() == home.parent / folder / "x"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("~/x", "{home}/x"),
        ("~", "{home}"),
        ("@/a/$KEY/b", "@/a/val/b"),
        ("@/a/${KEY}x", "@/a/valx"),
        ("@/a/$NOPE/b", "@/a//b"),  # Go: an unset variable is empty
        ("@/a/$", "@/a/$"),
        ("@/a/${}b", "@/a/b"),
        ("@/a/${KEY", "@/a/KEY"),  # Go eats the `${` and keeps the rest
        pytest.param("$NOPE/x", "/x", marks=pytest.mark.posix),  # no drive
        ("@/a/$1/b", "@/a//b"),
        ("@/a/${KEY}/$KEY", "@/a/val/val"),
    ],
)
def test_bazelisk_home_is_expanded_like_bazelisk(home, monkeypatch, value, expected):
    module = load_chore(CHORE)
    monkeypatch.setenv("KEY", "val")
    monkeypatch.setenv("BAZELISK_HOME", value.replace("@", DRIVE))
    expected = expected.replace("@", DRIVE).format(home=home)
    assert module.default_root("linux") == Path(expected)


@pytest.mark.parametrize(
    "value",
    ["relative", "~other/x", "$NOPE", pytest.param("$NOPE/x", marks=pytest.mark.windows)],
)
def test_bazelisk_home_must_be_absolute_after_expansion(monkeypatch, value):
    module = load_chore(CHORE)
    monkeypatch.setenv("BAZELISK_HOME", value)
    with pytest.raises(ValueError, match="BAZELISK_HOME"):
        module.default_root("linux")


def test_relative_home_is_an_error(home, now):
    result = chore(CHORE, home, now, env={"BAZELISK_HOME": "relative"})
    assert result.returncode == 1
    assert "BAZELISK_HOME" in result.stderr


# The user-level .bazeliskrc =====


def rc(home, text):
    path = home / ".bazeliskrc"
    path.write_text(text, encoding="utf-8")
    return path


def platform_default(home):
    caches = {"darwin": "Library/Caches", "win32": "AppData/Local"}
    return home / caches.get(sys.platform, ".cache") / "bazelisk"


def test_bazeliskrc_sets_the_home(home, root, now):
    rc(home, f"BAZELISK_HOME={root}\n")
    old = make_dir(root / "downloads" / "sha256" / "old")
    default = make_dir(platform_default(home) / "downloads" / "sha256" / "default")
    nights(home, now)
    assert not old.exists() and default.exists()


def test_environment_wins_over_bazeliskrc(home, root, now, tmp_path):
    rc(home, f"BAZELISK_HOME={tmp_path / 'from-file'}\n")
    from_file = make_dir(tmp_path / "from-file" / "downloads" / "sha256" / "x")
    old = make_dir(root / "downloads" / "sha256" / "old")
    nights(home, now, env=env_of(root))
    assert from_file.exists() and not old.exists()


def test_bazeliskrc_os_variable_wins_over_the_generic_environment(home, monkeypatch):
    """Bazelisk layers each variable: the file's OS variable beats the environment's generic one."""
    module = load_chore(CHORE)
    rc(
        home,
        f"BAZELISK_HOME_DARWIN={DRIVE}/file-mac\nBAZELISK_HOME_LINUX={DRIVE}/file-lin\n",
    )
    monkeypatch.setenv("BAZELISK_HOME", os.path.abspath("/env"))
    assert module.default_root("darwin") == Path(os.path.abspath("/file-mac"))
    assert module.default_root("linux") == Path(os.path.abspath("/file-lin"))
    monkeypatch.setenv("BAZELISK_HOME_LINUX", os.path.abspath("/env-lin"))
    assert module.default_root("linux") == Path(os.path.abspath("/env-lin"))
    assert module.default_root("darwin") == Path(os.path.abspath("/file-mac"))


def test_bazeliskrc_generic_variable_when_no_os_variable_is_set(home, monkeypatch):
    module = load_chore(CHORE)
    rc(home, f"BAZELISK_HOME={DRIVE}/file\n")
    assert module.default_root("linux") == Path(os.path.abspath("/file"))
    monkeypatch.setenv("BAZELISK_HOME_LINUX", os.path.abspath("/env-lin"))
    assert module.default_root("linux") == Path(os.path.abspath("/env-lin"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BAZELISK_HOME=@/a\n", "@/a"),
        ("  BAZELISK_HOME  =  @/a b \t\n", "@/a b"),
        ("BAZELISK_HOME=@/a\r\nOTHER=1\r\n", "@/a"),
        ("# BAZELISK_HOME=@/no\nBAZELISK_HOME=@/a\n", "@/a"),
        ("BAZELISK_HOME=@/first\nBAZELISK_HOME=@/last\n", "@/last"),
        ("junk line\nBAZELISK_HOME=@/a=b\n", "@/a=b"),
        ("BAZELISK_HOME=@/a\nBAZELISK_HOME=\n", None),  # an empty value counts as not set
        (" # BAZELISK_HOME=@/no\n", None),  # only a line that starts with # is a comment
        ("USE_BAZEL_VERSION=1\n", None),
        ("", None),
        ("BAZELISK_HOME=@/a\x1c\n", "@/a\x1c"),  # Go TrimSpace keeps U+001C
        ("BAZELISK_HOME=\u00a0@/a\u2003\n", "@/a"),
    ],
)
def test_bazeliskrc_is_parsed_like_bazelisk(home, text, expected):
    module = load_chore(CHORE)
    rc(home, text.replace("@", DRIVE))
    fallback = home / ".cache" / "bazelisk"
    expected = Path(expected.replace("@", DRIVE)) if expected else fallback
    assert module.default_root("linux") == expected


def test_bazeliskrc_value_is_expanded(home, monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("KEY", "val")
    rc(home, "BAZELISK_HOME=~/x/$KEY\n")
    assert module.default_root("linux") == home / "x" / "val"


def test_bazeliskrc_relative_value_is_an_error(home, now):
    rc(home, "BAZELISK_HOME=relative\n")
    result = chore(CHORE, home, now)
    assert result.returncode == 1
    assert "BAZELISK_HOME" in result.stderr


def test_missing_bazeliskrc_gives_no_warning(home, now):
    result = chore(CHORE, home, now)
    assert result.returncode == 0
    assert "WARNING" not in result.stderr


@pytest.mark.parametrize("kind", ["oversized", "unreadable", "directory"])
def test_unusable_bazeliskrc_gives_one_warning_and_the_default(home, root, now, kind):
    path = home / ".bazeliskrc"
    if kind == "oversized":
        path.write_text(f"BAZELISK_HOME={root}\n" + "#" * (1 << 20))
    elif kind == "unreadable":
        path.write_text(f"BAZELISK_HOME={root}\n")
    else:
        path.mkdir()
    old = make_dir(root / "downloads" / "sha256" / "old")
    default = make_dir(platform_default(home) / "downloads" / "sha256" / "old")
    with unlistable(path) if kind == "unreadable" else nullcontext():
        result = nights(home, now)
    assert old.exists() and not default.exists()
    lines = [line for line in result.stderr.splitlines() if str(path) in line]
    assert len(lines) == 1 and lines[0].startswith("WARNING")
