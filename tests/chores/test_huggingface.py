import os
from pathlib import Path

import pytest
from dirfixtures import (
    DAY,
    chore,
    dry_run_changes_nothing,
    load_chore,
    make_dir,
    make_file,
    stamp_tree,
    state_units,
    two_nights,
)

pytest_plugins = ["dirplugin"]  # the fixtures home, now and held

CHORE = "huggingface"


@pytest.fixture
def hf(home):
    """The default HF_HOME. huggingface_hub uses `~/.cache` on macOS too."""
    return home / ".cache" / "huggingface"


def nights(home, now, *fresh, **kw):
    return two_nights(CHORE, home, now, *fresh, **kw)


def test_huggingface_reaps_idle_and_keeps_fresh(home, hf, now):
    old = make_dir(hf / "hub" / "models--org--old")
    fresh = make_dir(hf / "hub" / "models--org--fresh")
    old_xet = make_dir(hf / "xet" / "old-cache")
    fresh_xet = make_dir(hf / "xet" / "fresh-cache")
    nights(home, now, fresh, fresh_xet)
    assert not old.exists() and fresh.exists()
    assert not old_xet.exists() and fresh_xet.exists()
    assert (hf / "hub").is_dir() and (hf / "xet").is_dir()


def test_huggingface_hub_kinds(home, hf, now):
    gone = [
        make_dir(hf / "hub" / f"{kind}--org--name") for kind in ("models", "datasets", "spaces")
    ]
    kept = [
        make_dir(hf / "hub" / ".locks"),
        make_file(hf / "hub" / "version.txt"),
        make_dir(hf / "hub" / "other--org--name"),
        make_dir(hf / "hub" / "model--org--name"),
        make_dir(hf / "hub" / "models-org"),
    ]
    nights(home, now)
    assert not any(path.exists() for path in gone)
    assert all(path.exists() for path in kept)
    assert not any(unit.endswith(("version.txt", ".locks")) for unit in state_units(CHORE))


def test_huggingface_only_hub_and_xet_are_cleaned(home, hf, now):
    others = [
        make_dir(hf / "assets"),
        make_file(hf / "token"),
        make_dir(hf / "stored_tokens"),
        make_dir(hf / "modules"),
    ]
    nights(home, now)
    assert all(path.exists() for path in others)


def test_huggingface_logs_untouched(home, hf, now):
    logs = make_dir(hf / "xet" / "logs")
    stamp_tree(logs, now - 400 * DAY)
    control = make_dir(hf / "xet" / "chunk-cache")
    result = nights(home, now)
    assert not control.exists()  # the chore ran
    assert (logs / "data").exists()
    assert str(logs) not in result.stderr
    assert not any(unit.startswith(str(logs)) for unit in state_units(CHORE))


# The default root =====


def test_default_root_is_hf_home(home, hf, now, tmp_path):
    other = tmp_path / "hf-home"
    default = make_dir(hf / "hub" / "models--org--default")
    old = make_dir(other / "hub" / "models--org--old")
    nights(home, now, env={"HF_HOME": str(other)})
    assert default.exists() and not old.exists()


def test_default_root_follows_xdg_cache_home(home, now, tmp_path):
    xdg = tmp_path / "xdg"
    old = make_dir(xdg / "huggingface" / "hub" / "models--org--old")
    nights(home, now, env={"XDG_CACHE_HOME": str(xdg)})
    assert not old.exists()


def test_default_root_is_in_dot_cache(home, hf, now):
    old = make_dir(hf / "hub" / "models--org--old")
    nights(home, now)
    assert not old.exists()


def test_hf_home_wins_over_xdg_cache_home(home, now, tmp_path):
    xdg_old = make_dir(tmp_path / "xdg" / "huggingface" / "hub" / "models--org--x")
    old = make_dir(tmp_path / "hf-home" / "hub" / "models--org--old")
    env = {"XDG_CACHE_HOME": str(tmp_path / "xdg"), "HF_HOME": str(tmp_path / "hf-home")}
    nights(home, now, env=env)
    assert xdg_old.exists() and not old.exists()


def test_default_root_expands_like_huggingface_hub(home, monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("HF_HOME", "~/a/$HF_SUB/b")
    monkeypatch.setenv("HF_SUB", "mid")
    assert module.default_root() == home / "a" / "mid" / "b"
    monkeypatch.delenv("HF_HOME")
    monkeypatch.setenv("XDG_CACHE_HOME", "~/$HF_SUB/cache")
    assert module.default_root() == home / "mid" / "cache" / "huggingface"


def test_default_root_rejects_a_relative_path(monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("XDG_CACHE_HOME", "relative")
    with pytest.raises(ValueError, match="must be an absolute path"):
        module.default_root()


@pytest.mark.parametrize(
    "env", [{"HF_HOME": "relative/dir"}, {"HF_HOME": ""}, {"XDG_CACHE_HOME": ""}]
)
def test_relative_root_is_an_error(home, now, env):
    result = chore(CHORE, home, now, env=env)
    assert result.returncode == 1
    assert "must be an absolute path" in result.stderr


# The hub and xet overrides =====


def test_hf_hub_cache_moves_the_hub(home, hf, now, tmp_path):
    default = make_dir(hf / "hub" / "models--org--default")
    default_xet = make_dir(hf / "xet" / "default")
    old = make_dir(tmp_path / "hub-cache" / "models--org--old")
    old_xet_in_home = make_dir(hf / "xet" / "old")
    nights(home, now, env={"HF_HUB_CACHE": str(tmp_path / "hub-cache")})
    assert default.exists() and not old.exists()
    assert not old_xet_in_home.exists() and not default_xet.exists()  # xet stays in HF_HOME


def test_legacy_huggingface_hub_cache_moves_the_hub(home, hf, now, tmp_path):
    default = make_dir(hf / "hub" / "models--org--default")
    old = make_dir(tmp_path / "legacy" / "models--org--old")
    nights(home, now, env={"HUGGINGFACE_HUB_CACHE": str(tmp_path / "legacy")})
    assert default.exists() and not old.exists()


def test_hf_hub_cache_wins_over_the_legacy_variable(home, now, tmp_path):
    legacy = make_dir(tmp_path / "legacy" / "models--org--x")
    old = make_dir(tmp_path / "new" / "models--org--old")
    env = {"HF_HUB_CACHE": str(tmp_path / "new"), "HUGGINGFACE_HUB_CACHE": str(tmp_path / "legacy")}
    nights(home, now, env=env)
    assert legacy.exists() and not old.exists()


def test_hf_xet_cache_moves_xet(home, hf, now, tmp_path):
    default = make_dir(hf / "xet" / "default")
    old = make_dir(tmp_path / "xet-cache" / "old")
    old_hub = make_dir(hf / "hub" / "models--org--old")
    logs = make_dir(tmp_path / "xet-cache" / "logs")
    nights(home, now, env={"HF_XET_CACHE": str(tmp_path / "xet-cache")})
    assert default.exists() and not old.exists()
    assert not old_hub.exists()  # the hub stays in HF_HOME
    assert (logs / "data").exists()


def test_hub_variables_are_expanded_and_the_xet_variable_is_not(home, monkeypatch):
    module = load_chore(CHORE)
    monkeypatch.setenv("HF_SUB", "mid")
    monkeypatch.setenv("HF_HUB_CACHE", "~/a/$HF_SUB")
    assert module.cache_dirs(None)[0] == home / "a" / "mid"
    monkeypatch.delenv("HF_HUB_CACHE")
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", "~/b/$HF_SUB")
    assert module.cache_dirs(None)[0] == home / "b" / "mid"
    monkeypatch.setenv("HF_XET_CACHE", os.path.abspath("/x/$HF_SUB"))
    assert module.cache_dirs(None)[1] == Path(os.path.abspath("/x/$HF_SUB"))


def test_cache_dirs_without_variables_follow_hf_home(home, monkeypatch):
    module = load_chore(CHORE)
    hf = home / ".cache" / "huggingface"
    assert module.cache_dirs(None) == (hf / "hub", hf / "xet")
    monkeypatch.setenv("HF_HOME", os.path.abspath("/h"))
    assert module.cache_dirs(None) == (
        Path(os.path.abspath("/h/hub")),
        Path(os.path.abspath("/h/xet")),
    )
    assert module.cache_dirs(Path(os.path.abspath("/r"))) == (
        Path(os.path.abspath("/r/hub")),
        Path(os.path.abspath("/r/xet")),
    )


@pytest.mark.parametrize("name", ["HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_XET_CACHE"])
@pytest.mark.parametrize("value", ["", "relative/dir"])
def test_relative_cache_variable_is_an_error(home, now, name, value):
    result = chore(CHORE, home, now, env={name: value})
    assert result.returncode == 1
    assert name in result.stderr and "must be an absolute path" in result.stderr


def test_the_xet_variable_is_not_expanded(home, now):
    result = chore(CHORE, home, now, env={"HF_XET_CACHE": "~/xet"})
    assert result.returncode == 1
    assert "HF_XET_CACHE" in result.stderr


def test_hf_home_is_not_read_when_both_caches_are_set(home, now, tmp_path):
    old = make_dir(tmp_path / "hub" / "models--org--old")
    env = {
        "HF_HOME": "relative",
        "HF_HUB_CACHE": str(tmp_path / "hub"),
        "HF_XET_CACHE": str(tmp_path / "xet"),
    }
    nights(home, now, env=env)
    assert not old.exists()


def test_root_wins_over_the_cache_variables(home, now, tmp_path):
    env_hub = make_dir(tmp_path / "env-hub" / "models--org--x")
    env_xet = make_dir(tmp_path / "env-xet" / "x")
    other = tmp_path / "root"
    old = make_dir(other / "hub" / "models--org--old")
    old_xet = make_dir(other / "xet" / "old")
    env = {"HF_HUB_CACHE": str(tmp_path / "env-hub"), "HF_XET_CACHE": str(tmp_path / "env-xet")}
    nights(home, now, root=other, env=env)
    assert env_hub.exists() and env_xet.exists()
    assert not old.exists() and not old_xet.exists()


def test_a_cache_that_holds_the_other_is_no_error(home, hf, now):
    """HF_XET_CACHE can name the hub. Each entry is still one unit."""
    old = make_dir(hf / "hub" / "models--org--old")
    result = nights(home, now, env={"HF_XET_CACHE": str(hf / "hub")})
    assert not old.exists()
    assert "0 errors" in result.stderr


@pytest.mark.parametrize("variable", ["HF_HUB_CACHE", "HF_XET_CACHE"])
def test_symlinked_cache_variable_is_followed(home, now, tmp_path, variable):
    real = tmp_path / "real"
    old = make_dir(real / "models--org--old")
    link = tmp_path / "link"
    link.symlink_to(real)
    result = nights(home, now, env={variable: str(link)})
    assert link.is_symlink() and not old.exists()
    assert f"{link} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr
    assert str(old) in state_units(CHORE)


# Symlinks =====


@pytest.mark.parametrize("level", ["", "hub", "xet"])
def test_symlinked_hf_home_hub_and_xet_are_followed(home, hf, now, tmp_path, level):
    target = tmp_path / "target"
    old_hub = make_dir(target / "hub" / "models--org--old")
    old_xet = make_dir(target / "xet" / "old")
    link = hf / level if level else hf
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target / level if level else target)
    result = nights(home, now)
    reached = {"": [old_hub, old_xet], "hub": [old_hub], "xet": [old_xet]}[level]
    assert link.is_symlink()
    assert not any(path.exists() for path in reached)
    assert len(list(target.rglob("data"))) == 2 - len(reached)
    assert f"{link} resolves to {target / level}" in result.stderr
    assert "is a symlink, so" not in result.stderr


def test_symlinked_hub_entry_is_removed_not_followed(home, hf, now, tmp_path):
    target = make_dir(tmp_path / "elsewhere")
    (hf / "hub").mkdir(parents=True)
    (hf / "hub" / "models--org--link").symlink_to(target)
    nights(home, now)
    assert not os.path.lexists(hf / "hub" / "models--org--link")
    assert (target / "data").exists()


def test_missing_root_is_no_error(home, now):
    result = chore(CHORE, home, now)
    assert result.returncode == 0, result.stderr
    assert "0 errors" in result.stderr


def test_huggingface_dry_run_changes_nothing(home, hf, now):
    units = [make_dir(hf / "hub" / "models--org--old"), make_dir(hf / "xet" / "old")]
    make_dir(hf / "xet" / "logs")
    dry_run_changes_nothing(CHORE, home, now, units)
