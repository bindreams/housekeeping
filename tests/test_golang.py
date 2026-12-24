import os
from pathlib import Path

import pytest

from housekeeping.golang import user_cache_dir

RELATIVE = ["relative", ".", pytest.param("/no-drive", marks=pytest.mark.windows)]


def test_macos_uses_home_library_caches_and_ignores_xdg(isolated_env, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert user_cache_dir("darwin") == isolated_env / "Library" / "Caches"


@pytest.mark.parametrize("platform", ["linux", "freebsd"])
def test_any_other_platform_is_unix(isolated_env, monkeypatch, platform):
    assert user_cache_dir(platform) == isolated_env / ".cache"
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert user_cache_dir(platform) == Path(os.path.abspath("/xdg"))


def test_an_empty_xdg_cache_home_counts_as_unset(isolated_env, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "")
    assert user_cache_dir("linux") == isolated_env / ".cache"


@pytest.mark.parametrize("value", RELATIVE)
def test_a_relative_xdg_cache_home_is_an_error(monkeypatch, value):
    monkeypatch.setenv("XDG_CACHE_HOME", value)
    with pytest.raises(ValueError, match="XDG_CACHE_HOME must be an absolute path"):
        user_cache_dir("linux")


@pytest.mark.parametrize("value", RELATIVE)
def test_a_relative_local_app_data_is_an_error(monkeypatch, value):
    """Go would take it from the working directory of the tool, which the chore cannot know."""
    monkeypatch.setenv("LOCALAPPDATA", value)
    with pytest.raises(ValueError, match="LOCALAPPDATA must be an absolute path"):
        user_cache_dir("win32")


def test_a_relative_xdg_cache_home_does_not_matter_on_macos(isolated_env, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    assert user_cache_dir("darwin") == isolated_env / "Library" / "Caches"


@pytest.mark.parametrize("value", [None, ""])
@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_a_missing_home_is_an_error_as_in_go(monkeypatch, platform, value):
    monkeypatch.delenv("HOME")
    if value is not None:
        monkeypatch.setenv("HOME", value)
    with pytest.raises(ValueError, match="HOME"):
        user_cache_dir(platform)


def test_an_absolute_xdg_cache_home_needs_no_home(monkeypatch):
    monkeypatch.delenv("HOME")
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))
    assert user_cache_dir("linux") == Path(os.path.abspath("/xdg"))


def test_user_cache_dir_windows(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", os.path.abspath("/local"))
    monkeypatch.setenv("XDG_CACHE_HOME", os.path.abspath("/xdg"))  # Go does not read it there
    assert user_cache_dir("win32") == Path(os.path.abspath("/local"))


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_local_app_data_is_an_error_as_in_go(monkeypatch, value):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    if value is not None:
        monkeypatch.setenv("LOCALAPPDATA", value)
    with pytest.raises(ValueError, match="LocalAppData"):
        user_cache_dir("win32")
