#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""Print the release tree of a commit: its tree, with the pin of every chore set to that commit.

Usage: release_tree.py <commit>, in a clone that has the commit.
In `chores/*.py`, the one `branch = "main"` of the PEP 723 block becomes `rev = "<commit>"`.
The script fails when a chore has no such pin, or when a chore changes in any other line.
It writes the new objects to the repository and prints the tree id. It touches no work tree.
"""

import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

BLOCK = re.compile(r"(?m)^# /// script$\s(?P<body>(?:^#(?: .*)?$\s)+)^# ///$")
PIN = 'branch = "main"'


def git(*args: str, env=None, stdin: bytes | None = None) -> bytes:
    done = subprocess.run(["git", *args], input=stdin, env=env, capture_output=True, check=False)
    if done.returncode != 0:
        sys.exit(f"git {' '.join(args)} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def source_of(block: str) -> dict:
    """The `housekeeping` entry of `[tool.uv.sources]` in a PEP 723 block."""
    lines = (line[2:] if line.startswith("# ") else "" for line in block.splitlines())
    return tomllib.loads("\n".join(lines))["tool"]["uv"]["sources"]["housekeeping"]


def pin(text: str, rev: str, name: str) -> str:
    """The text of a chore with its pin set to `rev`. Fail unless only the pin line changes."""
    found = BLOCK.search(text)
    if found is None:
        sys.exit(f"{name}: no PEP 723 header")
    block = found[0]
    try:
        source = source_of(found["body"])
    except (KeyError, ValueError) as error:
        sys.exit(f"{name}: no housekeeping source in the header: {error!r}")
    if source.get("branch") != "main" or "rev" in source:
        sys.exit(f"{name}: the pin is not branch = main: {source}")
    if block.count(PIN) != 1:
        sys.exit(f"{name}: the header has {block.count(PIN)} lines with {PIN}, not 1")
    new = text[: found.start()] + block.replace(PIN, f'rev = "{rev}"') + text[found.end() :]
    old_lines, new_lines = text.splitlines(keepends=True), new.splitlines(keepends=True)
    changed = [i for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b]
    if len(old_lines) != len(new_lines) or len(changed) != 1:
        sys.exit(f"{name}: more than the pin line changed")
    return new


def main(commit: str) -> None:
    rev = git("rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
    listing = git("ls-tree", "-z", rev, "chores/").split(b"\0")
    chores = []
    for entry in filter(None, listing):
        meta, path = entry.decode().split("\t", 1)
        if path.endswith(".py"):
            chores.append((meta.split()[0], path))
    if not chores:
        sys.exit("no chores/*.py in the commit")
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        git("read-tree", rev, env=env)
        for mode, path in chores:
            if mode not in ("100644", "100755"):
                sys.exit(f"{path}: mode {mode} is not a regular file")
            text = git("cat-file", "blob", f"{rev}:{path}").decode("utf-8")
            blob = git("hash-object", "-w", "--stdin", stdin=pin(text, rev, path).encode("utf-8"))
            git("update-index", "--cacheinfo", f"{mode},{blob.decode().strip()},{path}", env=env)
        print(git("write-tree", env=env).decode().strip())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
