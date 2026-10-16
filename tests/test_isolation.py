"""The autouse fixture in conftest.py must hide the real environment from every test."""

import os

import pytest

REAL_HOME = "/real/home/of/the/user"
# Written out in full, so that weakening the fixture cannot weaken this test.
POLLUTION = {
    **{
        f"{prefix}PROBE": "leak"
        for prefix in (
            "XDG_",
            "UV_",
            "BAZELISK_",
            "npm_config_",
            "NPM_CONFIG_",
            "HOMEBREW_",
            "RUSTUP_",
            "CARGO_",
            "HF_",
            "DOCKER_",
            "PRE_COMMIT",
            "PREK_",
            "GIT_",
            "HOUSEKEEPING_",
            "NODE_",
            "FNM_",
        )
    },
    "VIRTUAL_ENV": "leak",
    "CONDA_PREFIX": "leak",
    "RUSTC_BOOTSTRAP": "leak",
}


@pytest.fixture(scope="module", autouse=True)
def _polluted_session_env():
    """Fill the process environment before the function-scoped fixtures run."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", REAL_HOME)
        for name, value in POLLUTION.items():
            patch.setenv(name, value)
        yield


def test_no_listed_variable_reaches_a_test():
    assert sorted(set(POLLUTION) & set(os.environ)) == []


def test_home_is_inside_the_test_directory(tmp_path, isolated_env):
    assert os.environ["HOME"] != REAL_HOME
    assert os.path.expanduser("~") == str(isolated_env)
    assert isolated_env.is_relative_to(tmp_path)
    assert isolated_env.is_dir()
