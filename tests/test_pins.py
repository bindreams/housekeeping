import pytest
from conftest import CHORES

from housekeeping_runner.pins import pin_of, pin_set


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path


def block(source):
    lines = ["# /// script", "# [tool.uv.sources]", f"# housekeeping = {source}", "# ///"]
    return "\n".join(lines) + "\n"


def test_pin_set_collects_rev_and_branch_sorted(tmp_path):
    chores = [
        write(tmp_path, "a.py", block('{ git = "u", rev = "zzz" }')),
        write(tmp_path, "b.py", block('{ git = "u", branch = "main" }')),
        write(tmp_path, "c.py", "print(1)\n"),
        write(tmp_path, "d.py", "# /// script\n# dependencies = []\n# ///\n"),
        write(tmp_path, "e.py", block('{ path = "../x" }')),
    ]
    assert pin_set(chores)[0] == ["main", "zzz"]


def test_malformed_block_adds_nothing(tmp_path):
    chores = [write(tmp_path, "a.py", "# /// script\n# not toml =\n# ///\n")]
    assert pin_set(chores)[0] == []


@pytest.mark.parametrize("value", ["[" * 200000, "9" * 5000], ids=["deeply nested", "5000 digits"])
def test_toml_that_escapes_the_decoder_error_is_a_warning(tmp_path, value):
    chore = write(tmp_path, "a.py", f"# /// script\n# a = {value}\n# ///\n")
    warnings: list[str] = []
    assert pin_of(chore, warnings) is None
    assert len(warnings) == 1 and "cannot read the pins" in warnings[0]


# Repository pins =====

HEADER = """\
# /// script
# requires-python = ">=3.12"
# dependencies = ["housekeeping"]
#
# [tool.uv.sources]
# housekeeping = { git = "https://github.com/bindreams/housekeeping", branch = "main" }
# ///
"""


def chore_files():
    return [*sorted(CHORES.glob("*.py")), CHORES / "_template.py.txt"]


@pytest.mark.parametrize("path", chore_files(), ids=lambda path: path.name)
def test_pins_on_main(path):
    assert path.read_text().startswith("#!/usr/bin/env -S uv run --script\n" + HEADER)
    assert pin_of(path, []) == "main"
