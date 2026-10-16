"""Fixtures of the directory-only chore tests. A test module loads them with `pytest_plugins`."""

import os
import subprocess
import sys
import time

import pytest


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


@pytest.fixture
def held():
    """Start a child that holds a file open and prints `ready`. It stops when stdin closes."""
    children = []

    def start(path):
        code = "import os, sys; f = open(os.environ['HK_PATH']); print('ready', flush=True); sys.stdin.read()"
        child = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "HK_PATH": str(path)},
        )
        children.append(child)
        assert child.stdout.readline().strip() == "ready"

    yield start
    for child in children:
        child.stdin.close()
        child.wait()
