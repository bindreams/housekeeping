"""Everything that differs by platform. The rest of the runtime never asks which one it is on.

open_dir(path, *, grantable): the Dir at a path, links in the path followed; a walk enters
through it. Only a grantable Dir may have its own mode changed.
atime_tracked(path): whether the file system that holds the path records reads.
"""

import sys

from housekeeping.platform._common import Dir

if sys.platform == "darwin":
    from housekeeping.platform._macos import atime_tracked, open_dir
else:
    from housekeeping.platform._linux import atime_tracked, open_dir

__all__ = ["Dir", "atime_tracked", "open_dir"]
