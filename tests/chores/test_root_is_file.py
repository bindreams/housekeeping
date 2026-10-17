import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import run_chore, simulate_now

pytest_plugins = ["dirplugin"]  # the fixtures home and now

CACHE = "Library/Caches" if sys.platform == "darwin" else ".cache"


def fake_tool(tmp_path: Path, name: str, printed: Path) -> Path:
    """A tool that prints `printed` for every command, except `--version`, which gives a uv version."""
    script = tmp_path / "bin" / name
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$1" = "--version" ]; then echo 'uv 0.13.1 (abc123 2026-10-14 aarch64-apple-darwin)'; exit 0; fi
        echo '{printed}'
        """)
    )
    script.chmod(0o755)
    return script


@dataclass(frozen=True)
class Case:
    chore: str
    path: str  # where the regular file goes, relative to the temp directory
    key: dict[str, str] = field(
        default_factory=dict
    )  # config keys; `$FILE` is the file, `$PARENT` its directory
    env: dict[str, str] = field(default_factory=dict)  # environment; same words
    tool: str | None = None  # a fake tool that prints this path, and goes in `executable`


def case(chore, path="file", *, key=None, env=None, tool=None):
    return Case(chore, path, key or {}, env or {}, tool)


ROOT = {"root": "$FILE"}
CASES = {
    "uv-key": case("uv", key=ROOT, tool="$FILE"),
    "uv-reported": case("uv", tool="$FILE"),
    "prek-key": case("prek", key=ROOT),
    "prek-env": case("prek", env={"PREK_HOME": "$FILE"}),
    "pre-commit-key": case("pre-commit", key=ROOT),
    "pre-commit-env": case("pre-commit", env={"PRE_COMMIT_HOME": "$FILE"}),
    "npm-key": case("npm", key=ROOT),
    "npm-cache-dir": case("npm", tool="$FILE"),
    "npm-cacache": case("npm", "cache/_cacache", tool="$PARENT"),
    "brew": case("brew", tool="$FILE"),
    "rustup-key": case("rustup", key=ROOT),
    "rustup-env": case("rustup", env={"RUSTUP_HOME": "$FILE"}),
    "cargo": case("cargo", env={"CARGO_HOME": "$FILE"}),
    "huggingface-key": case("huggingface", key=ROOT),
    "huggingface-home": case("huggingface", env={"HF_HOME": "$FILE"}),
    "huggingface-hub": case("huggingface", env={"HF_HUB_CACHE": "$FILE"}),
    "huggingface-xet": case("huggingface", env={"HF_XET_CACHE": "$FILE"}),
    "huggingface-hub-below-key": case("huggingface", "root/hub", key={"root": "$PARENT"}),
    "bazelisk-key": case("bazelisk", key=ROOT),
    "bazelisk-env": case("bazelisk", env={"BAZELISK_HOME": "$FILE"}),
    "diffoci-key": case("diffoci", key=ROOT),
    "diffoci-env": case("diffoci", env={"DIFFOCI_LOCAL_CACHE": "$FILE"}),
    "cargo-xwin-key": case("cargo-xwin", key=ROOT),
    "cargo-xwin-env": case("cargo-xwin", env={"XWIN_CACHE_DIR": "$FILE"}),
    "vscode-cpptools-key": case("vscode-cpptools", key=ROOT),
    "jetbrains-dotnet-share": case("jetbrains-dotnet", "home/.local/share/JetBrains"),
    "jetbrains-monorepo-bazel-root": case("jetbrains-monorepo", key={"bazel-root": "$FILE"}),
    **{
        f"jetbrains-monorepo-{tool}": case("jetbrains-monorepo", f"home/{CACHE}/JetBrains/{tool}")
        for tool in ("monorepo-tools", "analyzer", "monorepo-bazelisk", "java-cmd", "Qodana")
    },
}
if sys.platform == "darwin":
    support = "home/Library/Application Support/JetBrains"
    CASES["jetbrains-dotnet-support"] = case("jetbrains-dotnet", support)


@pytest.mark.parametrize("name", CASES)
def test_a_root_that_is_a_regular_file_is_an_error(name, home, now, tmp_path):
    """The chore reports the root and deletes nothing, as uv does."""
    case = CASES[name]
    file = tmp_path / case.path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("x")

    def fill(text: str) -> str:
        return text.replace("$FILE", str(file)).replace("$PARENT", str(file.parent))

    section = {key: fill(value) for key, value in case.key.items()}
    if case.tool is not None:
        section["executable"] = str(fake_tool(tmp_path, case.chore, Path(fill(case.tool))))
    env = {key: fill(value) for key, value in case.env.items()}
    config = {"chores": {case.chore: section}}
    result = run_chore(case.chore, home, config, {**simulate_now(now), **env})
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1, result.stderr
    assert f"{file} is not a directory" in result.stderr
    assert file.read_text() == "x"


# A bad root skips only itself --------------------------------------------------------------------


@dataclass(frozen=True)
class Apart:
    """One root is a regular file. Another root has an idle unit that the chore deletes.

    `bad` and `good` are relative to the temp directory. In `key` and `env`, `$BAD` is the file,
    `$BAD_PARENT` its directory and `$GOOD_ROOT` the directory `good_root`.
    """

    chore: str
    bad: str  # the regular file
    good: str  # a file in the idle unit, which is its directory
    key: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    good_root: str = ""


def apart(chore, bad, good, *, key=None, env=None, good_root=""):
    return Apart(chore, bad, good, key or {}, env or {}, good_root)


JB = f"home/{CACHE}/JetBrains"
APART = {
    "huggingface-hub-is-file": apart(
        "huggingface",
        "hub-file",
        "home/.cache/huggingface/xet/old/chunk",
        env={"HF_HUB_CACHE": "$BAD"},
    ),
    "huggingface-xet-is-file": apart(
        "huggingface",
        "xet-file",
        "home/.cache/huggingface/hub/models--org--old/blob",
        env={"HF_XET_CACHE": "$BAD"},
    ),
    "huggingface-hub-below-key-is-file": apart(
        "huggingface",
        "root/hub",
        "root/xet/old/chunk",
        key={"root": "$BAD_PARENT"},
    ),
    "huggingface-home-is-file-hub-set-apart": apart(
        "huggingface",
        "home-file",
        "other/hub/models--org--old/blob",
        env={"HF_HOME": "$BAD", "HF_HUB_CACHE": "$GOOD_ROOT"},
        good_root="other/hub",
    ),
    "huggingface-home-is-file-xet-set-apart": apart(
        "huggingface",
        "home-file",
        "other/xet/old/chunk",
        env={"HF_HOME": "$BAD", "HF_XET_CACHE": "$GOOD_ROOT"},
        good_root="other/xet",
    ),
    "jetbrains-monorepo-flat-tool-is-file": apart(
        "jetbrains-monorepo", f"{JB}/java-cmd", f"{JB}/Qodana/old/data"
    ),
    "jetbrains-monorepo-deep-tool-is-file": apart(
        "jetbrains-monorepo", f"{JB}/monorepo-tools", f"{JB}/analyzer/a/old/data"
    ),
    "jetbrains-monorepo-bazel-root-is-file": apart(
        "jetbrains-monorepo",
        "bazel-file",
        f"{JB}/monorepo-bazelisk/old/data",
        key={"bazel-root": "$BAD"},
    ),
}
if sys.platform == "darwin":
    share = "home/.local/share/JetBrains"
    support = "home/Library/Application Support/JetBrains"
    APART["jetbrains-dotnet-share-is-file"] = apart(
        "jetbrains-dotnet", share, f"{support}/BuildCache/a/old/data"
    )
    APART["jetbrains-dotnet-support-is-file"] = apart(
        "jetbrains-dotnet", support, f"{share}/BuildCache/a/old/data"
    )


@pytest.mark.parametrize("name", APART)
def test_a_bad_root_skips_only_itself(name, home, now, tmp_path):
    """The error is reported on each night, and the idle units of the other roots go."""
    case = APART[name]
    bad = tmp_path / case.bad
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("x")
    unit = tmp_path / case.good
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("x")
    unit = unit.parent  # the unit is the directory of the file
    good_root = tmp_path / case.good_root

    def fill(text: str) -> str:
        return (
            text.replace("$BAD_PARENT", str(bad.parent))
            .replace("$BAD", str(bad))
            .replace("$GOOD_ROOT", str(good_root))
        )

    config = {"chores": {case.chore: {key: fill(value) for key, value in case.key.items()}}}
    env = {key: fill(value) for key, value in case.env.items()}
    for night in (now, now + 3 * 86400):
        result = run_chore(case.chore, home, config, {**simulate_now(night), **env})
        assert "Traceback" not in result.stderr, result.stderr
        assert result.returncode == 1, result.stderr
        assert f"{bad.resolve()} is not a directory" in result.stderr
        assert bad.read_text() == "x"
        if night == now:
            assert unit.exists()
    assert not unit.exists()
