from datetime import timedelta
from importlib.metadata import version

__version__ = version("housekeeping")

TRACKED = timedelta(days=2)
UNTRACKED = timedelta(days=14)
RESCUE = timedelta(days=90)
