"""The names of the entries that housekeeping makes in the caches."""

import re

TRASH_NAME = ".housekeeping-trash"
SIBLING_PREFIX = f"{TRASH_NAME}-"
CLAIMED_SUFFIX = "-claimed"
_SIBLING = re.compile(re.escape(SIBLING_PREFIX) + f"[0-9a-f]{{16}}({CLAIMED_SUFFIX})?")


def is_sibling(name: str) -> bool:
    """True for the exact name of a unit that `trash.remove` deletes in place, also once claimed."""
    return _SIBLING.fullmatch(name) is not None


def is_own(name: str) -> bool:
    """True for the exact name of a trash directory or of a sibling.

    Such an entry belongs to `trash.purge`. So it is no unit, and neither its contents nor its
    times say anything about the units beside it or around it.
    """
    return name == TRASH_NAME or is_sibling(name)
