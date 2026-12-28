import os
from pathlib import Path

import pytest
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

CHORE = "cargo-xwin"


def nights(home, now, *fresh, **kw):
    return two_nights(CHORE, home, now, *fresh, **kw)


@pytest.fixture
def root(home):
    return home / "xwin-cache"


def env_of(root):
    return {"XWIN_CACHE_DIR": str(root)}


def layout(root, tmp_path):
    """What cargo-xwin makes: `xwin` with its DONE marker, `cmake`, and two tool symlinks."""
    make_file(root / "xwin" / "DONE")
    make_file(root / "xwin" / "crt" / "include" / "x.h")
    make_file(root / "cmake" / "clang-cl" / "override.cmake")
    tools = tmp_path / "toolchain"
    make_file(tools / "rust-lld")
    make_file(tools / "llvm-ar")
    (root / "lld-link").symlink_to(tools / "rust-lld")
    (root / "llvm-lib").symlink_to(tools / "llvm-ar")
    return tools


def test_cargo_xwin_reaps_idle_and_keeps_fresh(home, root, now, tmp_path):
    tools = layout(root, tmp_path)
    nights(home, now, root / "xwin", env=env_of(root))
    assert (root / "xwin" / "DONE").exists() and (root / "xwin" / "crt").is_dir()
    assert not (root / "cmake").exists()
    assert not os.path.lexists(root / "lld-link") and not os.path.lexists(root / "llvm-lib")
    assert (tools / "rust-lld").exists() and (tools / "llvm-ar").exists()  # links, not targets
    assert root.is_dir()


def test_xwin_directory_is_one_unit_with_its_marker(home, root, now, tmp_path):
    layout(root, tmp_path)
    nights(home, now, env=env_of(root))
    assert not (root / "xwin").exists()
    assert str(root / "xwin" / "DONE") not in state_units(CHORE)
    assert str(root / "xwin") in state_units(CHORE)


def test_windows_msvc_sysroot_is_a_unit(home, root, now):
    old = make_file(root / "windows-msvc-sysroot" / "DONE")
    nights(home, now, env=env_of(root))
    assert not old.exists()


def test_symlinked_root_is_followed(home, root, now, tmp_path):
    real = tmp_path / "real"
    old = make_dir(real / "xwin")
    root.symlink_to(real)
    result = nights(home, now, env=env_of(root))
    assert root.is_symlink() and real.is_dir() and not old.exists()
    assert f"{root} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr
    assert str(real / "xwin") in state_units(CHORE)


def test_missing_root_is_no_error(home, root, now):
    result = chore(CHORE, home, now, env=env_of(root))
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_cargo_xwin_dry_run_changes_nothing(home, root, now, tmp_path):
    layout(root, tmp_path)
    units = [root / "xwin", root / "cmake", root / "lld-link", root / "llvm-lib"]
    dry_run_changes_nothing(CHORE, home, now, units, env=env_of(root))


# The default root =====


@pytest.mark.macos
def test_default_root_on_macos(home, now):
    old = make_dir(home / "Library" / "Caches" / "cargo-xwin" / "xwin")
    nights(home, now)
    assert not old.exists()


@pytest.mark.linux
def test_default_root_on_linux(home, now):
    old = make_dir(home / ".cache" / "cargo-xwin" / "xwin")
    nights(home, now)
    assert not old.exists()


@pytest.mark.windows
def test_default_root_on_windows(home, now):
    old = make_dir(home / "AppData" / "Local" / "cargo-xwin" / "xwin")
    nights(home, now)
    assert not old.exists()


@pytest.mark.windows
@pytest.mark.parametrize("value", [None, "", os.path.abspath("/other")])
def test_default_root_on_windows_is_in_the_known_folder(tmp_path, monkeypatch, value):
    """The dirs crate asks the system, and never reads `LOCALAPPDATA`."""
    module = load_chore(CHORE)
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path / "known"))
    monkeypatch.delenv("LOCALAPPDATA")
    if value is not None:
        monkeypatch.setenv("LOCALAPPDATA", value)
    assert module.default_root() == tmp_path / "known" / "cargo-xwin"


def test_default_root_unit(home, monkeypatch):
    module = load_chore(CHORE)
    assert module.default_root("darwin") == home / "Library" / "Caches" / "cargo-xwin"
    assert module.default_root("linux") == home / ".cache" / "cargo-xwin"
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert module.default_root("linux") == Path(os.path.abspath("/xdg/cargo-xwin"))
    assert module.default_root("darwin") == home / "Library" / "Caches" / "cargo-xwin"


@pytest.mark.parametrize("value", ["", "relative"])
def test_dirs_crate_ignores_an_empty_or_relative_xdg_cache_home(home, monkeypatch, value):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", value)
    assert module.default_root("linux") == home / ".cache" / "cargo-xwin"


def test_xwin_cache_dir_is_the_root(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XWIN_CACHE_DIR", os.path.abspath("/given"))
    assert module.default_root("linux") == Path(os.path.abspath("/given"))
    assert module.default_root("darwin") == Path(os.path.abspath("/given"))


@pytest.mark.parametrize("value", ["", "relative"])
def test_xwin_cache_dir_must_be_absolute(home, now, value):
    result = chore(CHORE, home, now, env={"XWIN_CACHE_DIR": value})
    assert result.returncode == 1
    assert "XWIN_CACHE_DIR" in result.stderr
