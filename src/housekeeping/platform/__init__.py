"""Everything that differs by platform.

Every "is this a link?" goes through lstat, scandir or is_link. A link is a symlink, and on
Windows any name-surrogate reparse point, such as a junction.
lstat(path, *, dir_fd=None): os.lstat, reporting every link as S_IFLNK. Dir.lstat is the same.
scandir(path): os.scandir. An entry's is_symlink(), and its is_dir() and stat() with
follow_symlinks=False, apply the same rule.
is_link(path): os.path.islink with the same rule.

open_dir(path, *, grantable, seen=None): the Dir at a path, where a walk enters. Only a
grantable Dir may have its own mode changed. Without `seen`, links in the path are followed
and the Dir may be unable to list. With `seen` (from lstat), the path itself is opened as
Dir.open opens an entry: FileNotFoundError when it vanished, None when another object stands
there. Without `seen` it never returns None.
atime_tracked(path): whether the file system that holds the path records reads.
rearm_atime(path, info): Dir.rearm_atime for a file reached by its path, not following a link.
read_quietly(path): a context manager that yields an fd for reading a file this program does
not own. The atime stays as it was where the platform can keep it.
move(src, dst): rename on one file system, atomically, to a path where nothing stands. Raises
InUse when the platform refuses to move something in use, and OSError(EXDEV) across file systems.
Dir.open, unlink and rmdir raise InUse when a process keeps the entry to itself, and unlink also
when the platform does not delete a file that a process has loaded.
move_back(src, dst): undo a move. It never replaces a file, a link or a directory with entries:
when the path was used again, it raises OSError and both stay.
sync_file(fd): make what was written to an open file survive a power loss. Dir.sync does the
same for the names in a directory.
used_paths(): the paths that processes of this user use, without the directories above them.
Raises InUseUnknown. A process that hides what it uses is logged.
holds_loaded_file(path): whether a process runs a program or uses a DLL that is a file at or below
the path. A link is not followed, and an entry that `names.is_own` names does not count. Raises
OSError when that cannot be known, and InUse when the path changes while it looks. Always False on
POSIX, where used_paths reports such files. Always False on a network share, where nothing is asked:
`move` refuses a file that was loaded through that share, and a program that loaded it by another
path is not seen.
canonical(path): the real path, in the form used_paths reports. A symlink keeps its own name. What
is missing stays as it is spelled. Raises OSError when Windows cannot open what exists.
try_lock(path, *, create=True): a context manager that yields whether it took the lock that
the tools take on the file, without waiting.
woken_by_signals(): a context manager that yields what ChoreProcess.start takes as `signals`, so
that a signal ends the wait. Leave it after `finish` or `kill_tree`. Raises OSError when the
system refuses what it needs.
ChoreProcess: a started chore in a group of its own. After `wait` has returned, `finish` gives the
exit code. Otherwise kill_tree kills the group. Only one of the two is called, and once. Only during
`wait` may a signal handler raise. On POSIX, a killed process may still be ending when kill_tree
returns, and what an ended chore leaves running goes on after `finish`. On Windows, both return when
the tree has ended, and it also ends with the runner, however that ends.
`note`, a function that `start` takes: it gets each `Note` about the end at once, because the wait
for the end has no limit. Also when `start` raises. It must not raise.
TERMINATION_SIGNALS: the signals that the runner turns into an exit.
readlink(path): os.readlink, for any path that lstat accepts, in the platform's plain spelling.
EINVAL for what is no link, and another OSError for a link whose target cannot be known.
realpath(path, *, strict=False): os.path.realpath, for any path that lstat accepts.
leads_away(link, root): whether the link leads to a place that can be a directory below `root`
under a name that no comparison of paths shows. It opens nothing there. `root` is a real path.
Never on POSIX. On Windows: a share, or a drive letter that this session lacks. If `root` is on a
share itself: all but that share.
mount_points(): the mount points that a delete could enter. Raises OSError when they are not known.
None on Windows, where a volume mounted to a folder is a link.
has_long_component(path): whether lstat's ENAMETOOLONG for the path means that no entry can have it.
command_line(program, args): what subprocess takes to run the program, also a batch file in a
directory with any name. On Windows, cmd.exe still parses the arguments of a batch file, so a path
cannot be one.
escape_literals(value): a value of the config file, with a backslash before each character that the
expansion of variables treats as special and this platform does not.
writable(directory): whether this user may create and delete entries in it.
raise_file_limit(): raise the open-file limit; returns a list of each `Note` to log.
"""

import sys

from housekeeping.platform._common import Dir, InUse, InUseUnknown, Note

if sys.platform == "darwin":
    from housekeeping.platform._macos import (
        TERMINATION_SIGNALS,
        ChoreProcess,
        atime_tracked,
        canonical,
        command_line,
        escape_literals,
        has_long_component,
        holds_loaded_file,
        is_link,
        leads_away,
        lstat,
        mount_points,
        move,
        move_back,
        open_dir,
        raise_file_limit,
        read_quietly,
        readlink,
        realpath,
        rearm_atime,
        scandir,
        sync_file,
        try_lock,
        used_paths,
        woken_by_signals,
        writable,
    )
elif sys.platform == "win32":
    from housekeeping.platform._windows import (
        TERMINATION_SIGNALS,
        ChoreProcess,
        atime_tracked,
        canonical,
        command_line,
        escape_literals,
        has_long_component,
        holds_loaded_file,
        is_link,
        leads_away,
        lstat,
        mount_points,
        move,
        move_back,
        open_dir,
        raise_file_limit,
        read_quietly,
        readlink,
        realpath,
        rearm_atime,
        scandir,
        sync_file,
        try_lock,
        used_paths,
        woken_by_signals,
        writable,
    )
else:
    from housekeeping.platform._linux import (
        TERMINATION_SIGNALS,
        ChoreProcess,
        atime_tracked,
        canonical,
        command_line,
        escape_literals,
        has_long_component,
        holds_loaded_file,
        is_link,
        leads_away,
        lstat,
        mount_points,
        move,
        move_back,
        open_dir,
        raise_file_limit,
        read_quietly,
        readlink,
        realpath,
        rearm_atime,
        scandir,
        sync_file,
        try_lock,
        used_paths,
        woken_by_signals,
        writable,
    )

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "Dir",
    "InUse",
    "InUseUnknown",
    "Note",
    "atime_tracked",
    "canonical",
    "command_line",
    "escape_literals",
    "has_long_component",
    "holds_loaded_file",
    "is_link",
    "leads_away",
    "lstat",
    "mount_points",
    "move",
    "move_back",
    "open_dir",
    "raise_file_limit",
    "read_quietly",
    "readlink",
    "realpath",
    "rearm_atime",
    "scandir",
    "sync_file",
    "try_lock",
    "used_paths",
    "woken_by_signals",
    "writable",
]
