import os
import plistlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SETUP = Path(__file__).resolve().parent.parent / "setup"
PLIST = SETUP / "macos" / "io.github.bindreams.housekeeping.plist"
LINUX = SETUP / "linux"


def load_plist():
    with PLIST.open("rb") as source:
        return plistlib.load(source)


def path_before_local_bin(script):
    """The absolute PATH entries that the plist command puts before $HOME/.local/bin."""
    value = re.search(r"export PATH=(\S+?);", script).group(1)
    entries = value.split(":")
    return [e for e in entries[: entries.index("$HOME/.local/bin")] if e.startswith("/")]


def test_path_before_local_bin_reads_the_plist():
    assert path_before_local_bin(load_plist()["ProgramArguments"][2]) == [
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]


def test_plist_test_refuses_a_real_binary_on_path(monkeypatch, tmp_path):
    monkeypatch.setattr(
        os.path, "lexists", lambda path: path.endswith("/opt/homebrew/bin/housekeeping")
    )
    with pytest.raises(AssertionError, match="would run instead of the fake"):
        test_plist_runs_in_launchd_env(tmp_path)


def test_plist_parses():
    data = load_plist()
    assert data["Label"] == "io.github.bindreams.housekeeping"
    assert data["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert data["ProgramArguments"][:2] == ["/bin/sh", "-c"]


@pytest.mark.macos
def test_plutil_lint():
    result = subprocess.run(
        ["plutil", "-lint", str(PLIST)], check=False, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_plist_runs_in_launchd_env(tmp_path):
    fake = tmp_path / "launchd-home"
    binary = fake / ".local" / "bin" / "housekeeping"
    binary.parent.mkdir(parents=True)
    argv_file = tmp_path / "argv"
    binary.write_text(f'#!/bin/sh\necho "$@" > "{argv_file}"\n')
    binary.chmod(0o755)
    command = load_plist()["ProgramArguments"]
    for entry in path_before_local_bin(command[2]):
        assert not os.path.lexists(os.path.join(entry, "housekeeping")), (
            f"{entry}/housekeeping exists and would run instead of the fake: remove it to run this test"
        )
    result = subprocess.run(
        command,
        env={"HOME": str(fake), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert argv_file.exists(), (
        "the fake housekeeping did not run: a real one earlier in PATH ran instead, "
        "or the command did not reach $HOME/.local/bin"
    )
    assert argv_file.read_text().strip() == "run"
    assert (fake / ".local" / "state" / "housekeeping" / "launchd.log").exists()


@pytest.mark.linux
def test_systemd_verify(tmp_path):
    analyze = shutil.which("systemd-analyze")
    assert analyze is not None, "systemd-analyze is required for this test"
    fake = tmp_path / "systemd-home"
    binary = fake / ".local" / "bin" / "housekeeping"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    result = subprocess.run(
        [
            analyze,
            "--user",
            "verify",
            str(LINUX / "housekeeping.service"),
            str(LINUX / "housekeeping.timer"),
        ],
        env={"HOME": str(fake), "PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(runtime)},
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
