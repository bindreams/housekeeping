"""The runtime pins of the chores, read from their PEP 723 blocks."""

import re
import tomllib
from pathlib import Path

_BLOCK = re.compile(r"(?m)^# /// script$\s(?P<body>(?:^#(?: .*)?$\s)+)^# ///$")


def pin_of(chore: Path, warnings: list[str]) -> str | None:
    """The rev (or branch) of the housekeeping git source, or None. Add a failure to warnings."""
    try:
        text = chore.read_text(encoding="utf-8")
    except (OSError, ValueError) as error:
        warnings.append(f"cannot read the pins of {chore}: {error}")
        return None
    found = _BLOCK.search(text)
    if found is None:
        return None
    lines = (line[2:] if line.startswith("# ") else "" for line in found["body"].splitlines())
    try:
        block = tomllib.loads("\n".join(lines))
        source = block.get("tool", {}).get("uv", {}).get("sources", {}).get("housekeeping")
    except (ValueError, RecursionError, AttributeError) as error:
        warnings.append(f"cannot read the pins of {chore}: {error}")
        return None
    if not isinstance(source, dict):
        return None
    pin = source.get("rev", source.get("branch"))
    return pin if isinstance(pin, str) else None


def pin_set(chores: list[Path]) -> tuple[list[str], list[str]]:
    """Return the sorted pins of all chores and the warnings. A chore without a pin adds nothing."""
    warnings: list[str] = []
    found = (pin_of(chore, warnings) for chore in chores)
    return sorted(pin for pin in found if pin is not None), warnings
