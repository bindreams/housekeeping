"""Delete the file objects of a uv cache that no archive uses.

uv 0.14.0, and an older one with a preview feature, keeps a file of a wheel once, as the object
`files-v0/<2 hex>/<digest>`, and hard-links it into each archive that has the file. Only archives
use an object, so one with a single link is unused. uv deletes it by the same rule
(`Cache::prune_archive_files` in uv's `crates/uv-cache/src/lib.rs` at 0.14.0).
"""

import stat
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path

from housekeeping import log, platform
from housekeeping.mode import dry_run
from housekeeping.reap import Context, reap, remove_empty
from housekeeping.units import Unit, at_depth, children


def reap_file_objects(ctx: Context, buckets: Iterable[Path]) -> None:
    """Delete each object with one link in the `files-v*` buckets, then the empty directories.

    Call it after the archives went, with the lock of the uv cache held. In a dry run, a link that
    an earlier `reap` of `ctx` would delete does not count.
    """
    shards: set[Path] = set()  # the directories `<2 hex>`
    inside: list[Path] = []  # everything in them
    unused: list[Path] = []
    unknown = 0
    for bucket in buckets:
        found = [*children(bucket, errors=ctx.errors), *at_depth(bucket, 2, errors=ctx.errors)]
        for path in found:
            in_shard = path.parent != bucket
            if in_shard:
                inside.append(path)
            try:
                info = platform.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                ctx.fail(f"{path}: {error}", path)
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if not in_shard and stat.S_ISDIR(info.st_mode):
                shards.add(path)
            elif not in_shard or not stat.S_ISREG(info.st_mode):
                log.info(f"unknown uv cache entry {path}")
            elif info.st_nlink < 1:
                unknown += 1
            elif info.st_nlink - ctx.would_unlink[info.st_dev, info.st_ino] == 1:
                unused.append(path)
    if unknown:
        log.warning(f"kept {unknown} file objects of uv: their link count is unknown")
    done: list[Unit] = []
    if unused:
        log.info(f"{len(unused)} file objects of uv are in no archive")
        # No time counts, only the links.
        done = reap(ctx, unused, age=timedelta(0), evidence=lambda _: 0.0, log_units=False)
    if not dry_run():
        remove_empty(
            ctx, shards - {path.parent for path in set(inside) - set(done)}, log_units=False
        )
