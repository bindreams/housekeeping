from dataclasses import dataclass, field

import pytest
from conftest import run_chore, simulate_now
from toolfixtures import naming_tool

pytest_plugins = ["dirplugin"]  # the fixtures home and now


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
    "bazelisk-key": case("bazelisk", key=ROOT),
    "bazelisk-env": case("bazelisk", env={"BAZELISK_HOME": "$FILE"}),
    "diffoci-key": case("diffoci", key=ROOT),
    "diffoci-env": case("diffoci", env={"DIFFOCI_LOCAL_CACHE": "$FILE"}),
    "cargo-xwin-key": case("cargo-xwin", key=ROOT),
    "cargo-xwin-env": case("cargo-xwin", env={"XWIN_CACHE_DIR": "$FILE"}),
    "vscode-cpptools-key": case("vscode-cpptools", key=ROOT),
}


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
        named = fill(case.tool)
        section["executable"] = str(
            naming_tool(tmp_path / "bin" / case.chore, case.chore, named).path
        )
    env = {key: fill(value) for key, value in case.env.items()}
    config = {"chores": {case.chore: section}}
    result = run_chore(case.chore, home, config, {**simulate_now(now), **env})
    assert "Traceback" not in result.stderr, result.stderr
    assert result.returncode == 1, result.stderr
    assert f"{file} is not a directory" in result.stderr
    assert file.read_text() == "x"
