"""Offline uv fixtures: a wheel, an sdist with an in-tree PEP 517 backend, and a git package."""

import hashlib
import io
import os
import subprocess
import tarfile
import zipfile
from pathlib import Path

from conftest import WINDOWS
from dirfixtures import make_dir

# A line of `uv --version` that the chores accept, for the fake uv of a test.
UV_VERSION = "uv 0.13.1 (abc123 2026-10-14 aarch64-apple-darwin)"

METADATA = "Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
WHEEL = "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n"

PYPROJECT = """\
[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[project]
name = "{name}"
version = "1.0"
"""

BACKEND = """\
import os
import zipfile

NAME = "{name}"
INFO = f"{{NAME}}-1.0.dist-info"


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    wheel = f"{{NAME}}-1.0-py3-none-any.whl"
    with zipfile.ZipFile(os.path.join(wheel_directory, wheel), "w") as z:
        z.writestr(f"{{NAME}}/__init__.py", "VALUE = {value}\\n")
        z.writestr(f"{{INFO}}/METADATA", f"Metadata-Version: 2.1\\nName: {{NAME}}\\nVersion: 1.0\\n")
        z.writestr(f"{{INFO}}/WHEEL", "{wheel_text}")
        z.writestr(f"{{INFO}}/RECORD", "")
    return wheel


def get_requires_for_build_wheel(config_settings=None):
    return []


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    os.makedirs(os.path.join(metadata_directory, INFO))
    with open(os.path.join(metadata_directory, INFO, "METADATA"), "w") as out:
        out.write(f"Metadata-Version: 2.1\\nName: {{NAME}}\\nVersion: 1.0\\n")
    return INFO
"""


def make_wheel(directory: Path, name: str, value: int = 1, *, padding: int = 0) -> Path:
    """A pure wheel `<name>-1.0` whose module has VALUE = value, and `padding` more bytes."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-1.0-py3-none-any.whl"
    info = f"{name}-1.0.dist-info"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}/__init__.py", f"VALUE = {value}\n{'#' * padding}")
        z.writestr(f"{info}/METADATA", METADATA.format(name=name))
        z.writestr(f"{info}/WHEEL", WHEEL)
        z.writestr(f"{info}/RECORD", "")
    return path


def _source_files(name: str, value: int) -> dict[str, str]:
    backend = BACKEND.format(name=name, value=value, wheel_text=WHEEL.replace("\n", "\\n"))
    return {"pyproject.toml": PYPROJECT.format(name=name), "backend.py": backend}


def make_sdist(directory: Path, name: str, value: int = 1) -> Path:
    """An sdist `<name>-1.0.tar.gz` that builds with a backend inside the archive."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-1.0.tar.gz"
    files = {**_source_files(name, value), "PKG-INFO": METADATA.format(name=name)}
    with tarfile.open(path, "w:gz") as archive:
        for relative, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{name}-1.0/{relative}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path


def make_git_package(directory: Path, name: str, value: int = 1) -> str:
    """A one-commit git repository. Return its `git+file://` requirement for `name`."""
    directory.mkdir(parents=True, exist_ok=True)
    for relative, text in _source_files(name, value).items():
        (directory / relative).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(directory)]
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *command], check=True, capture_output=True)
    return f"{name} @ git+{directory.as_uri()}"


# Archive pointers -----


def write_pointer_file(path: Path, archive: Path) -> None:
    """Point from `path` to the archive as uv does on Windows."""
    path.write_bytes(f"{archive.parent.name}/{archive.name}".encode())


def write_link(path: Path, archive: Path) -> None:
    """Point from `path` to the archive as uv does on macOS and Linux."""
    path.symlink_to(os.path.relpath(archive, path.parent))


write_pointer = write_pointer_file if WINDOWS else write_link  # what uv does on this system


def pointers_below(top: Path, cache: Path) -> dict[Path, Path]:
    """Each pointer that the real uv made below `top`, with the archive that it names."""
    if not WINDOWS:
        return {path: path.resolve(strict=True) for path in top.rglob("*") if path.is_symlink()}
    texts = {path: path.read_bytes() for path in top.rglob("*") if path.is_file()}
    return {
        path: cache / text.decode() for path, text in texts.items() if text.startswith(b"archive-v")
    }


# File objects -----


def share_file(archive: Path, name="module.so", size=5000) -> Path:
    """Put a file into the archive as uv 0.14.0 does: a hard link to an object, which is returned."""
    digest = hashlib.sha256(f"{archive}/{name}".encode()).hexdigest()
    path = archive.parent.parent / "files-v0" / digest[:2] / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    os.link(path, archive / name)
    return path


# Virtual environments in the cache -----


def make_environment(cache, tmp_path, name="tool-1a2b", *, finished=True, bucket="environments-v2"):
    """What `uv_virtualenv::create_venv` leaves. uv writes CACHEDIR.TAG first and pyvenv.cfg late."""
    interpreter = tmp_path / "interpreters" / "python3"
    interpreter.parent.mkdir(exist_ok=True)
    interpreter.write_text("an interpreter outside the cache")
    environment = make_dir(cache / bucket / name, "CACHEDIR.TAG")
    (environment / ".gitignore").write_text("*")
    (environment / "bin").mkdir()
    (environment / "bin" / "python").symlink_to(interpreter)
    (environment / "bin" / "python3").symlink_to("python")
    (environment / "bin" / "file").write_text("archive-v0/a1")  # no file here is a pointer
    make_dir(environment / "lib" / "site-packages", "module.py")
    (environment / "lib64").symlink_to("lib", target_is_directory=True)
    if finished:
        (environment / "pyvenv.cfg").write_text("home = x\n")
    return environment


def cached_environment(cache, tmp_path, *, finished=True):
    """What `uv run --with` leaves: an environment in the archive `env`, and its pointer."""
    environment = make_environment(cache, tmp_path, "env", finished=finished, bucket="archive-v0")
    pointer = make_dir(cache / "environments-v2" / "g", ".DS_Store") / "h"
    write_pointer(pointer, environment)
    return pointer, environment
