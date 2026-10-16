"""The run mode, read from the environment."""

import os


def dry_run() -> bool:
    """True when HOUSEKEEPING_DRY_RUN is 1. A dry run changes nothing in a cache or in a state file."""
    return os.environ.get("HOUSEKEEPING_DRY_RUN") == "1"
