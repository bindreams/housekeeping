"""One-line messages on stderr. A non-UTF-8 path never crashes the logger."""

import sys


def _write(level: str, message: str) -> None:
    stream = sys.stderr
    encoding = getattr(stream, "encoding", None) or "utf-8"
    text = message.replace("\n", "\\n").replace("\r", "\\r")
    line = f"{level}: {text}".encode(encoding, errors="backslashreplace").decode(encoding)
    print(line, file=stream)


def debug(message: str) -> None:
    _write("DEBUG", message)


def info(message: str) -> None:
    _write("INFO", message)


def warning(message: str) -> None:
    _write("WARNING", message)


def error(message: str) -> None:
    _write("ERROR", message)
