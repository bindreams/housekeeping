import os
import textwrap
import time

import pytest
from conftest import run_chore, simulate_now
from hookfixtures import put, snapshot, without

DAY = 86400


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


def fake_brew(tmp_path, output, code=0):
    """A script that records its arguments, one line each per call, in `brew-args`.

    For `--cache` it prints `$HOMEBREW_CACHE` if that is set, else `output`.
    Any other command writes `brew-other` and fails.
    """
    script = tmp_path / "bin" / "brew"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        printf '%s\\n' "$*" >> '{tmp_path}/brew-args'
        if [ "$*" != "--cache" ]; then
          : > '{tmp_path}/brew-other'
          exit 99
        fi
        echo "${{HOMEBREW_CACHE:-{output}}}"
        exit {code}
        """)
    )
    script.chmod(0o755)
    return script


def chore(home, at, exe, env=None):
    section = {"executable": str(exe)}
    return run_chore(
        "brew", home, {"chores": {"brew": section}}, {**simulate_now(at), **(env or {})}
    )


def calls(tmp_path):
    path = tmp_path / "brew-args"
    return path.read_text().splitlines() if path.exists() else []


def cache_with_downloads(tmp_path):
    cache = tmp_path / "Homebrew"
    downloads = cache / "downloads"
    put(downloads, "aaa--foo-1.0.tar.gz")
    put(downloads, "bbb--bar-2.0.tar.gz.incomplete")
    put(downloads, "ccc--dir", "inner")
    return cache, downloads


@pytest.mark.posix
def test_brew_old_downloads_reaped(home, tmp_path, now):
    cache, downloads = cache_with_downloads(tmp_path)
    outside = [
        put(cache, "foo--1.0"),  # `brew cleanup` handles the files outside `downloads`
        put(cache, "api", "formula.json"),
        put(cache, "Cask", "x"),
    ]
    exe = fake_brew(tmp_path, cache)
    early = chore(home, now + 13 * DAY, exe)
    assert early.returncode == 0, early.stderr
    assert len(list(downloads.iterdir())) == 3
    late = chore(home, now + 15 * DAY, exe)
    assert late.returncode == 0, late.stderr
    assert downloads.is_dir() and not list(downloads.iterdir())
    assert all(path.exists() for path in outside)
    assert "deleted" in late.stderr


@pytest.mark.posix
def test_brew_old_server_mtime_fresh_download_kept(home, tmp_path, now):
    """curl --remote-time gives a download the mtime of the server. The ctime is the download time."""
    cache, downloads = cache_with_downloads(tmp_path)
    for path in downloads.iterdir():
        os.utime(path, (now - 100 * DAY, now - 100 * DAY), follow_symlinks=False)
    exe = fake_brew(tmp_path, cache)
    early = chore(home, now + 13 * DAY, exe)
    assert early.returncode == 0, early.stderr
    assert len(list(downloads.iterdir())) == 3
    late = chore(home, now + 15 * DAY, exe)
    assert late.returncode == 0, late.stderr
    assert not list(downloads.iterdir())


@pytest.mark.posix
def test_brew_never_calls_cleanup(home, tmp_path, now):
    cache, _ = cache_with_downloads(tmp_path)
    exe = fake_brew(tmp_path, cache)
    result = chore(home, now + 15 * DAY, exe)
    assert result.returncode == 0, result.stderr
    assert calls(tmp_path) == ["--cache"]
    assert not (tmp_path / "brew-other").exists()


@pytest.mark.posix
def test_brew_cache_comes_from_brew_with_the_environment(home, tmp_path, now):
    """brew reads HOMEBREW_CACHE itself, so the chore must pass its environment on."""
    other = tmp_path / "other"
    stale = put(other, "downloads", "aaa--foo")
    exe = fake_brew(tmp_path, tmp_path / "unused")
    result = chore(home, now + 15 * DAY, exe, {"HOMEBREW_CACHE": str(other)})
    assert result.returncode == 0, result.stderr
    assert not stale.exists()


@pytest.mark.posix
def test_brew_symlink_in_downloads_is_removed_not_followed(home, tmp_path, now):
    cache, downloads = cache_with_downloads(tmp_path)
    target = put(tmp_path, "elsewhere", "file")
    (downloads / "ddd--link").symlink_to(target)
    result = chore(home, now + 15 * DAY, fake_brew(tmp_path, cache))
    assert result.returncode == 0, result.stderr
    assert not os.path.lexists(downloads / "ddd--link")
    assert target.exists()


@pytest.mark.posix
def test_brew_symlinked_downloads_skipped_and_warned_once(home, tmp_path, now):
    real = tmp_path / "real"
    stale = put(real, "aaa--foo")
    cache = tmp_path / "Homebrew"
    cache.mkdir()
    link = cache / "downloads"
    link.symlink_to(real)
    result = chore(home, now + 15 * DAY, fake_brew(tmp_path, cache))
    assert result.returncode == 0, result.stderr
    assert stale.exists()
    assert result.stderr.count(f"{link} is a symlink") == 1


@pytest.mark.posix
def test_brew_symlinked_cache_is_followed_and_downloads_below_it_is_still_skipped(
    home, tmp_path, now
):
    real = tmp_path / "real"
    stale = put(real, "downloads", "aaa--foo")
    cache = tmp_path / "Homebrew"
    cache.symlink_to(real)
    exe = fake_brew(tmp_path, cache)
    result = chore(home, now + 15 * DAY, exe)
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert f"{cache} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr
    elsewhere = tmp_path / "elsewhere"
    kept = put(elsewhere, "aaa--bar")
    stale.parent.rmdir()
    (real / "downloads").symlink_to(elsewhere)
    again = chore(home, now + 30 * DAY, exe)
    assert again.returncode == 0, again.stderr
    assert kept.exists()
    assert again.stderr.count(f"{real / 'downloads'} is a symlink") == 1


@pytest.mark.posix
@pytest.mark.parametrize("what", ["no-cache", "no-downloads"])
def test_brew_missing_cache_or_downloads_is_no_error(home, tmp_path, now, what):
    cache = tmp_path / "Homebrew"
    if what == "no-downloads":
        put(cache, "other")
    result = chore(home, now + 15 * DAY, fake_brew(tmp_path, cache))
    assert result.returncode == 0, result.stderr
    assert not (cache / "downloads").exists()


@pytest.mark.posix
def test_brew_failing_odd_and_missing_tool_are_errors(home, tmp_path, now):
    cache, downloads = cache_with_downloads(tmp_path)
    bad = [
        tmp_path / "nope",
        fake_brew(tmp_path, cache, code=3),
        fake_brew(tmp_path, "", code=0),
        fake_brew(tmp_path, "relative/path", code=0),
    ]
    for exe in bad:
        result = chore(home, now + 15 * DAY, exe)
        assert result.returncode == 1, (exe, result.stderr)
    assert len(list(downloads.iterdir())) == 3


@pytest.mark.posix
def test_brew_dry_run_changes_nothing(home, tmp_path, now):
    """The snapshot comes first. It covers the cache, the home and the unit times."""
    cache, _ = cache_with_downloads(tmp_path)
    put(cache, "foo--1.0")
    exe = fake_brew(tmp_path, cache)
    before = (snapshot(cache), without(home, snapshot(home), ".config"))
    result = chore(home, now + 15 * DAY, exe, {"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert "would delete" in result.stderr
    assert (snapshot(cache), without(home, snapshot(home), ".config")) == before
    assert calls(tmp_path) == ["--cache"]
