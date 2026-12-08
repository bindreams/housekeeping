"""Everything that differs by platform. The rest of the runtime never asks which one it is on.

open_dir(path, *, grantable, seen=None): the Dir at a path, where a walk enters. Only a
grantable Dir may have its own mode changed. Without `seen`, links in the path are followed
and the Dir may be unable to list. With `seen` (from lstat), the path itself is opened as
Dir.open opens an entry: FileNotFoundError when it vanished, None when another object stands
there. Without `seen` it never returns None.
atime_tracked(path): whether the file system that holds the path records reads.
rearm_atime(path, info): Dir.rearm_atime for a file reached by its path, not following a link.
"""

import sys

from housekeeping.platform._common import Dir

if sys.platform == "darwin":
    from housekeeping.platform._macos import atime_tracked, open_dir, rearm_atime
else:
    from housekeeping.platform._linux import atime_tracked, open_dir, rearm_atime

__all__ = ["Dir", "atime_tracked", "open_dir", "rearm_atime"]
