"""Windows. Every operation is a stub until the driver is written."""

import os
import signal
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import NoReturn, Self

from housekeeping.platform._common import Dir

__all__ = [
    "TERMINATION_SIGNALS",
    "ChoreProcess",
    "atime_tracked",
    "canonical",
    "is_link",
    "lstat",
    "move",
    "move_back",
    "open_dir",
    "raise_file_limit",
    "read_quietly",
    "rearm_atime",
    "scandir",
    "sync_file",
    "try_lock",
    "used_paths",
]

TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGBREAK)


def _missing(name: str) -> NoReturn:
    raise NotImplementedError(f"housekeeping.platform._windows.{name}")


def lstat(path: str | os.PathLike, *, dir_fd: int | None = None) -> os.stat_result:
    _missing("lstat")


def scandir(path: str | os.PathLike) -> AbstractContextManager[Iterator[os.DirEntry]]:
    _missing("scandir")


def is_link(path: str | os.PathLike) -> bool:
    _missing("is_link")


def open_dir(path: Path, *, grantable: bool, seen: os.stat_result | None = None) -> Dir | None:
    _missing("open_dir")


def atime_tracked(path: Path) -> bool:
    _missing("atime_tracked")


def rearm_atime(path: Path, info: os.stat_result) -> bool:
    _missing("rearm_atime")


def read_quietly(path: Path) -> AbstractContextManager[int]:
    _missing("read_quietly")


def move(src: Path, dst: Path) -> None:
    _missing("move")


def move_back(src: Path, dst: Path) -> None:
    _missing("move_back")


def sync_file(fd: int) -> None:
    _missing("sync_file")


def used_paths() -> frozenset[str]:
    _missing("used_paths")


def canonical(path: str) -> str:
    _missing("canonical")


def try_lock(path: Path, *, create: bool = True) -> AbstractContextManager[bool]:
    _missing("try_lock")


class ChoreProcess:
    @classmethod
    def start(cls, argv: list[str], *, env: dict[str, str], cwd: Path | None, out: int) -> Self:
        _missing("ChoreProcess.start")

    def wait(self, timeout: float) -> int:
        _missing("ChoreProcess.wait")

    def kill_tree(self) -> None:
        _missing("ChoreProcess.kill_tree")


def raise_file_limit() -> list[tuple[str, str]]:
    _missing("raise_file_limit")
