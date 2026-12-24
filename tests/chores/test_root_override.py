import sys
from dataclasses import dataclass

import pytest
from dirfixtures import make_dir, two_nights

pytest_plugins = ["dirplugin"]  # the fixtures home and now


@dataclass(frozen=True)
class Case:
    default: str  # the default root below the fake home, on this platform
    units: tuple[str, ...]  # unit paths below a root
    variable: str | None = None  # the environment variable that sets the root


CACHE = {"darwin": "Library/Caches", "win32": "AppData/Local"}.get(sys.platform, ".cache")
VSCODE = f"{CACHE}/Microsoft" if sys.platform == "win32" else CACHE

CASES = {
    "huggingface": Case(".cache/huggingface", ("hub/models--org--x", "xet/x")),
    "bazelisk": Case(f"{CACHE}/bazelisk", ("downloads/sha256/x",), "BAZELISK_HOME"),
    "diffoci": Case(f"{CACHE}/diffoci", ("blobs",), "DIFFOCI_LOCAL_CACHE"),
    "cargo-xwin": Case(f"{CACHE}/cargo-xwin", ("xwin",), "XWIN_CACHE_DIR"),
    "vscode-cpptools": Case(f"{VSCODE}/vscode-cpptools", ("aa",)),
}


@pytest.mark.parametrize("name", CASES)
def test_root_override(name, home, now, tmp_path):
    """The config key `root` wins over the default and over the environment variable."""
    case = CASES[name]
    decoys = [make_dir(home / case.default / unit) for unit in case.units]
    env = {}
    if case.variable:
        decoys += [make_dir(tmp_path / "env" / unit) for unit in case.units]
        env = {case.variable: str(tmp_path / "env")}
    other = tmp_path / "elsewhere"
    old = [make_dir(other / unit) for unit in case.units]
    two_nights(name, home, now, root=other, env=env)
    assert all(path.exists() for path in decoys)
    assert not any(path.exists() for path in old)
