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

CHORE = "vscode-cpptools"


def nights(home, now, *fresh, **kw):
    return two_nights(CHORE, home, now, *fresh, **kw)


@pytest.fixture
def root(home):
    return home / "cpptools-cache"


def test_vscode_cpptools_reaps_idle_and_keeps_fresh(home, root, now):
    old = make_dir(root / "0123abcd")
    fresh = make_dir(root / "4567ef01")
    old_ipch = make_dir(root / "ipch" / "0123abcd")
    fresh_ipch = make_dir(root / "ipch" / "4567ef01")
    plain = make_file(root / "stray-file")
    nights(home, now, fresh, fresh_ipch, root=root)
    assert not old.exists() and fresh.exists()
    assert not old_ipch.exists() and fresh_ipch.exists()
    assert not plain.exists()
    assert (root / "ipch").is_dir() and root.is_dir()
    assert str(fresh) in state_units(CHORE)
    assert str(fresh_ipch) in state_units(CHORE)


def test_each_hash_directory_is_one_unit(home, root, now):
    make_file(root / "0123abcd" / "sub" / "deep")
    fresh_inner = make_file(root / "4567ef01" / "sub" / "deep")
    nights(home, now, fresh_inner, root=root)
    assert not (root / "0123abcd").exists()
    assert fresh_inner.exists()
    assert str(root / "4567ef01") in state_units(CHORE)
    assert str(root / "4567ef01" / "sub") not in state_units(CHORE)


def test_ipch_is_not_one_unit(home, root, now):
    """A fresh `ipch/<hash>` does not keep a stale one, and `ipch` is no unit."""
    stale = make_file(root / "ipch" / "0123abcd" / "x.ipch")
    fresh = make_file(root / "ipch" / "4567ef01" / "x.ipch")
    nights(home, now, fresh, root=root)
    assert not stale.parent.exists() and fresh.exists()
    assert str(root / "ipch") not in state_units(CHORE)
    assert str(fresh.parent) in state_units(CHORE)


def test_ipch_symlink_is_warned_once_and_skipped(home, root, now, tmp_path):
    target = make_dir(tmp_path / "target" / "aa")
    old = make_dir(root / "0123abcd")
    root.mkdir(exist_ok=True)
    (root / "ipch").symlink_to(tmp_path / "target")
    result = nights(home, now, root=root)
    assert (root / "ipch").is_symlink() and (target / "data").exists()
    assert not old.exists()
    assert result.stderr.count(f"{root / 'ipch'} is a symlink") == 1


def test_ipch_file_is_kept(home, root, now):
    plain = make_file(root / "ipch")
    nights(home, now, root=root)
    assert plain.exists()


def test_symlinked_root_is_followed_and_a_symlink_below_it_is_skipped(home, root, now, tmp_path):
    real = tmp_path / "real"
    old = make_dir(real / "0123abcd")
    old_ipch = make_dir(tmp_path / "ipch-target" / "aa")
    (real / "ipch").symlink_to(tmp_path / "ipch-target")
    root.symlink_to(real)
    result = nights(home, now, root=root)
    assert root.is_symlink() and not old.exists()
    assert (old_ipch / "data").exists()  # `ipch` is a symlink below the root
    assert result.stderr.count(f"{real / 'ipch'} is a symlink") == 1
    assert f"{root} resolves to {real}" in result.stderr
    assert str(real / "0123abcd") in state_units(CHORE)


def test_symlinked_root_cleans_the_real_ipch(home, root, now, tmp_path):
    real = tmp_path / "real"
    old_ipch = make_dir(real / "ipch" / "aa")
    root.symlink_to(real)
    nights(home, now, root=root)
    assert not old_ipch.exists() and (real / "ipch").is_dir()


def test_symlinked_unit_is_removed_not_followed(home, root, now, tmp_path):
    target = make_dir(tmp_path / "elsewhere")
    root.mkdir()
    (root / "link").symlink_to(target)
    nights(home, now, root=root)
    assert not (root / "link").is_symlink()
    assert (target / "data").exists()


def test_missing_root_is_no_error(home, root, now):
    result = chore(CHORE, home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_vscode_cpptools_dry_run_changes_nothing(home, root, now):
    units = [
        make_dir(root / "0123abcd"),
        make_file(root / "stray-file"),
        make_dir(root / "ipch" / "0123abcd"),
    ]
    dry_run_changes_nothing(CHORE, home, now, units, root=root)


# The default root =====


@pytest.mark.macos
def test_default_root_on_macos(home, now):
    old = make_dir(home / "Library" / "Caches" / "vscode-cpptools" / "aa")
    nights(home, now)
    assert not old.exists()


@pytest.mark.linux
def test_default_root_on_linux(home, now):
    old = make_dir(home / ".cache" / "vscode-cpptools" / "aa")
    nights(home, now)
    assert not old.exists()


@pytest.mark.windows
def test_default_root_on_windows(home, now):
    old = make_dir(home / "AppData" / "Local" / "Microsoft" / "vscode-cpptools" / "aa")
    nights(home, now)
    assert not old.exists()


def test_default_root_unit(home, monkeypatch):
    module = load_chore(CHORE)
    assert module.default_root("darwin") == home / "Library" / "Caches" / "vscode-cpptools"
    assert module.default_root("linux") == home / ".cache" / "vscode-cpptools"
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert module.default_root("linux") == Path(os.path.abspath("/xdg/vscode-cpptools"))
    assert module.default_root("darwin") == home / "Library" / "Caches" / "vscode-cpptools"
    monkeypatch.setenv("XDG_CACHE_HOME", "")  # the extension treats empty as not set
    assert module.default_root("linux") == home / ".cache" / "vscode-cpptools"


def test_default_root_rejects_a_relative_xdg_cache_home(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    with pytest.raises(ValueError, match="must be an absolute path"):
        module.default_root("linux")


def test_default_root_on_windows_is_below_local_app_data(monkeypatch, tmp_path):
    module = load_chore(CHORE)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))  # not read on Windows
    assert module.default_root("win32") == tmp_path / "Microsoft" / "vscode-cpptools"


@pytest.mark.parametrize("value", [None, "", "relative"])
def test_default_root_on_windows_needs_an_absolute_local_app_data(monkeypatch, value):
    module = load_chore(CHORE)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    if value is not None:
        monkeypatch.setenv("LOCALAPPDATA", value)
    with pytest.raises(ValueError, match="LOCALAPPDATA"):
        module.default_root("win32")
