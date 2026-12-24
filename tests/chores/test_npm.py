import base64
import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import (
    WINDOWS,
    Answer,
    home_env,
    program,
    run_chore,
    simulate_now,
    stamp,
)
from toolfixtures import naming_tool

DAY = 86400
# Where npm keeps its cache by default, below the home.
DEFAULT_CACHE = Path("AppData/Local/npm-cache" if WINDOWS else ".npm")


@pytest.fixture
def home(isolated_env):
    return isolated_env


@pytest.fixture
def now():
    """A time just after every file that the test creates."""
    return time.time() + 60


# Helpers -----


def chore(home, at, *, root=None, exe=None, env=None):
    """Run the chore with npm offline, so that no test needs the network."""
    section = {}
    if root is not None:
        section["root"] = str(root)
    if exe is not None:
        section["executable"] = str(exe)
    child_env = {**simulate_now(at), "npm_config_offline": "true", **(env or {})}
    return run_chore("npm", home, {"chores": {"npm": section}}, child_env)


def nights(home, now, **kw):
    """Two nights, 3 days apart. The second one may delete. Return the second result."""
    first = chore(home, now, **kw)
    assert first.returncode == 0, first.stderr
    return chore(home, now + 3 * DAY, **kw)


def put(root, *parts):
    path = root.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x")
    return path


def snapshot(root):
    """Every path below root with its mode, size and mtime, and the atime of each file.

    The runner reads its own state file, so that atime is left out.
    """
    found = {}
    for top, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = os.path.join(top, name)
            info = os.lstat(path)
            own = "/housekeeping/" in path
            atime = None if own or stat.S_ISDIR(info.st_mode) else info.st_atime_ns
            found[path] = (info.st_mode, info.st_size, info.st_mtime_ns, atime)
    return found


def without(home, found, *names):
    """Drop the paths that the test setup or the runner own, such as `.config` and `.local`."""
    skip = tuple(str(home / name) for name in names)
    return {
        path: value
        for path, value in found.items()
        if not any(path == top or path.startswith(top + os.sep) for top in skip)
    }


def files_below(root):
    return sorted(p.relative_to(root) for p in root.rglob("*") if p.is_file())


# Real npm -----


def real_npm():
    """The npm on PATH. On Windows it is `npm.cmd`, which a bare `npm` does not start."""
    found = shutil.which("npm")
    assert found, "The npm tests need the real npm on PATH."
    return found


def npm(home, cache, logs, *args, cwd, check=True, offline=True):
    """The real npm with a fake HOME, a private cache and private logs, and no network.

    `offline=False` allows the network. The test then passes `--registry` for its own server.
    """
    env = {
        **home_env(home),
        "PATH": os.environ["PATH"],
        "npm_config_cache": str(cache),
        "npm_config_logs_dir": str(logs),
        "npm_config_offline": str(offline).lower(),
        "npm_config_update_notifier": "false",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
    }
    return subprocess.run(
        [real_npm(), *args],
        env=env,
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
        timeout=300,  # failure bound: a hung npm fails the test
    )


@pytest.fixture
def tarball(tmp_path, home):
    """A local package, packed by the real npm without a network."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.json").write_text('{"name": "foo", "version": "1.0.0"}')
    (source / "index.js").write_text("module.exports = 1;\n")
    out = tmp_path / "packed"
    out.mkdir()
    npm(
        home,
        tmp_path / "pack-cache",
        tmp_path / "pack-logs",
        "pack",
        "--pack-destination",
        str(out),
        cwd=source,
    )
    return out / "foo-1.0.0.tgz"


def install(home, cache, tmp_path, tarball, name):
    """Install the tarball into a new project. Return the project."""
    project = tmp_path / name
    project.mkdir()
    (project / "package.json").write_text("{}")
    npm(home, cache, tmp_path / f"{name}-logs", "install", str(tarball), cwd=project)
    return project


@pytest.mark.npm
def test_aged_cache_reaped_and_npm_recovers(home, tmp_path, tarball, now):
    cache = tmp_path / "private-cache"
    first = install(home, cache, tmp_path, tarball, "first")
    assert (first / "node_modules" / "foo" / "index.js").exists()
    cached = files_below(cache / "_cacache")
    assert any(p.parts[0] == "content-v2" for p in cached)
    assert any(p.parts[0] == "index-v5" for p in cached)

    result = nights(home, now, root=cache / "_cacache")
    assert result.returncode == 0, result.stderr
    left = files_below(cache / "_cacache")
    assert not any(p.parts[0] in ("content-v2", "index-v5") for p in left), left

    second = install(home, cache, tmp_path, tarball, "second")
    assert (second / "node_modules" / "foo" / "index.js").exists()
    npm(home, cache, tmp_path / "cache-logs", "cache", "add", str(tarball), cwd=second)
    assert any(p.parts[0] == "content-v2" for p in files_below(cache / "_cacache"))


@pytest.mark.npm
def test_content_gone_but_index_kept_npm_recovers(home, tmp_path, tarball, now):
    """The accepted case: an index entry stays, its content is deleted. npm fails once at most."""
    cache = tmp_path / "private-cache"
    install(home, cache, tmp_path, tarball, "first")
    root = cache / "_cacache"
    indexes = [p for p in root.joinpath("index-v5").rglob("*") if p.is_file()]
    assert indexes
    for path in indexes:  # fresh at the second night, so only the content is idle
        stamp(path, now + 3 * DAY)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    left = files_below(root)
    assert not any(p.parts[0] == "content-v2" for p in left), left
    assert any(p.parts[0] == "index-v5" for p in left), left

    project = tmp_path / "second"
    project.mkdir()
    (project / "package.json").write_text("{}")
    args = (home, cache, tmp_path / "second-logs", "install", str(tarball))
    npm(*args, cwd=project, check=False)  # this command may fail
    npm(*args, cwd=project)  # the next one must work
    assert (project / "node_modules" / "foo" / "index.js").exists()


class Registry:
    """An npm registry on 127.0.0.1 that serves one package, and the paths that npm asked for."""

    def __init__(self, tarball):
        self.name = "foo"
        data = Path(tarball).read_bytes()
        tarball_path = f"/{self.name}/-/{Path(tarball).name}"
        self._lock = threading.Lock()
        self._paths = []
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with registry._lock:
                    registry._paths.append(self.path)
                if self.path == f"/{registry.name}":
                    body = registry.packument.encode()
                    kind = "application/json"
                elif self.path == tarball_path:
                    body, kind = data, "application/octet-stream"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=31536000")
                self.send_header("ETag", '"x' + str(len(body)) + '"')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        # Port 0 binds at once, so the port is known before any client runs.
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/"
        digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
        self.packument = json.dumps(
            {
                "name": self.name,
                "dist-tags": {"latest": "1.0.0"},
                "versions": {
                    "1.0.0": {
                        "name": self.name,
                        "version": "1.0.0",
                        "dist": {
                            "tarball": self.url.rstrip("/") + tarball_path,
                            "integrity": f"sha512-{digest}",
                            "shasum": hashlib.sha1(data).hexdigest(),
                        },
                    }
                },
            }
        )
        self._thread = threading.Thread(target=self._server.serve_forever)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()  # returns when serve_forever has stopped
        self._thread.join()
        self._server.server_close()

    def requests(self):
        with self._lock:
            return list(self._paths)


@pytest.fixture
def registry(tarball):
    with Registry(tarball) as running:
        yield running


@pytest.mark.npm
def test_content_gone_but_index_kept_registry_install_fails_once(home, tmp_path, registry, now):
    """The accepted case with a registry, like the real one: its answers stay fresh for one year.

    npm uses the fresh index entry, finds no content and fails with ENOENT. It makes no request.
    The next command fetches the package again and works.
    """
    cache = tmp_path / "private-cache"
    root = cache / "_cacache"

    def registry_install(name):
        project = tmp_path / name
        project.mkdir()
        (project / "package.json").write_text("{}")
        before = len(registry.requests())
        result = npm(
            home, cache, tmp_path / f"{name}-logs", "install", registry.name,
            f"--registry={registry.url}",
            cwd=project, check=False, offline=False,
        )  # fmt: skip
        fetched = registry.requests()[before:]
        return result, fetched, (project / "node_modules" / "foo" / "index.js").exists()

    result, fetched, installed = registry_install("first")
    assert result.returncode == 0 and installed, result.stderr
    assert fetched == ["/foo", "/foo/-/foo-1.0.0.tgz"]

    for path in root.joinpath("index-v5").rglob("*"):
        if path.is_file():  # fresh at the second night, so only the content is idle
            stamp(path, now + 3 * DAY)
    nights_result = nights(home, now, root=root)
    assert nights_result.returncode == 0, nights_result.stderr
    left = files_below(root)
    assert not any(p.parts[0] == "content-v2" for p in left), left
    assert any(p.parts[0] == "index-v5" for p in left), left

    result, fetched, installed = registry_install("second")
    assert result.returncode != 0 and not installed
    assert "ENOENT" in result.stderr, result.stderr
    assert fetched == []

    result, fetched, installed = registry_install("third")
    assert result.returncode == 0 and installed, result.stderr
    assert fetched == ["/foo", "/foo/-/foo-1.0.0.tgz"]

    result, fetched, installed = registry_install("fourth")
    assert result.returncode == 0 and installed, result.stderr
    assert fetched == []  # the cache works again


def test_executable_override_used(home, tmp_path, now):
    default = home / DEFAULT_CACHE / "_cacache"
    decoy = put(default, "index-v5", "aa", "bb", "decoy")
    cache = tmp_path / "from-fake"
    stale = put(cache / "_cacache", "index-v5", "aa", "bb", "stale")
    fake = naming_tool(tmp_path / "bin" / "npm", "npm", cache)
    # npm takes the names in any case, so a second spelling could win.
    user = {"NPM_CONFIG_LOGS_DIR": "from-the-user", "NPM_CONFIG_UPDATE_NOTIFIER": "true"}
    result = nights(home, now, exe=fake.path, env=user)
    assert result.returncode == 0, result.stderr
    assert not stale.exists() and decoy.exists()
    assert len(fake.calls) == 2
    for call in fake.calls:
        settings = [(name.lower(), value) for name, value in call.env.items()]
        # The update notifier would write a stamp beside the cache and use the network.
        assert [v for n, v in settings if n == "npm_config_update_notifier"] == ["false"]
        [logs] = [value for name, value in settings if name == "npm_config_logs_dir"]
        assert Path(logs).name.startswith("housekeeping-npm-")


@pytest.mark.npm
def test_an_ampersand_in_the_temp_directory_is_no_command(home, tmp_path, now):
    """On Windows, npm is a batch file, and cmd.exe parses its command line."""
    stale = put(home / DEFAULT_CACHE / "_cacache", "index-v5", "aa", "bb", "stale")
    temp = tmp_path / "a&b"
    temp.mkdir()
    result = nights(home, now, env={"TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)})
    assert result.returncode == 0, result.stderr
    assert not stale.exists()


# Writes the logs directory that it got to `record`, then runs the real npm.
WRAPPER = """\
import os, subprocess, sys
from pathlib import Path
Path({record!a}).write_text(os.environ["npm_config_logs_dir"], encoding="utf-8")
sys.exit(subprocess.run([{npm!a}, *sys.argv[1:]]).returncode)
"""


@pytest.mark.npm
def test_user_logs_untouched_and_npm_logs_private(home, tmp_path, now):
    """The wrapper runs the real npm, and notes the logs directory that it got."""
    user_logs = home / DEFAULT_CACHE / "_logs"
    user_logs.mkdir(parents=True)
    for index in range(10):  # npm deletes the oldest logs beyond 10
        (user_logs / f"2020-01-0{index}T00_00_00_000Z-debug-0.log").write_text("old")
    record = tmp_path / "record"
    record.mkdir()
    private = tmp_path / "tmpdir"
    private.mkdir()
    source = WRAPPER.format(record=str(record / "logs"), npm=real_npm())
    wrapper = program(tmp_path / "bin" / "npm", source)
    before = without(home, snapshot(home), ".config", ".local")
    result = nights(home, now, exe=wrapper, env={"TMPDIR": str(private)})
    assert result.returncode == 0, result.stderr
    logs_dir = Path((record / "logs").read_text(encoding="utf-8"))
    assert logs_dir.parent == private
    assert not logs_dir.exists()
    assert without(home, snapshot(home), ".config", ".local") == before
    assert len(list(user_logs.iterdir())) == 10


@pytest.mark.npm
@pytest.mark.parametrize("where", ["home-default", "env-cache"])
def test_root_default_from_npm(home, tmp_path, now, where):
    if where == "home-default":
        cache, env = home / DEFAULT_CACHE, None
        other = tmp_path / "other"
    else:
        cache = tmp_path / "env-cache"
        env = {"npm_config_cache": str(cache)}
        other = home / DEFAULT_CACHE
    stale = put(cache / "_cacache", "content-v2", "sha512", "aa", "bb", "rest")
    decoy = put(other / "_cacache", "content-v2", "sha512", "aa", "bb", "rest")
    result = nights(home, now, env=env)
    assert result.returncode == 0, result.stderr
    assert not stale.exists() and decoy.exists()


@pytest.mark.npm
def test_npm_dry_run_changes_nothing(home, tmp_path, tarball, now):
    """The default root makes the chore run the real npm, so the dry run covers that npm.

    The snapshot comes before any chore run. The first night uses the `root` key, so no npm
    runs in it. Only the dry run runs npm, with the default settings.

    The snapshot cannot always show a write by npm: the update-notifier stamp write races the
    exit of npm. `test_executable_override_used` guards the setting that turns the notifier off.
    """
    cache = home / DEFAULT_CACHE
    npm(home, cache, tmp_path / "seed-logs", "cache", "add", str(tarball), cwd=tmp_path)
    assert any(p.parts[0] == "content-v2" for p in files_below(cache / "_cacache"))
    before = without(home, snapshot(home), ".config", ".local")  # the runner owns both
    first = chore(home, now, root=cache / "_cacache")
    assert first.returncode == 0, first.stderr
    result = chore(home, now + 3 * DAY, env={"HOUSEKEEPING_DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert "would delete" in result.stderr
    assert without(home, snapshot(home), ".config", ".local") == before


# Fake trees: no npm needed -----


def test_units_are_the_files_at_the_cacache_depths(home, tmp_path, now):
    cache = tmp_path / "_cacache"
    gone = [
        put(cache, "content-v2", "sha512", "aa", "bb", "rest"),
        put(cache, "content-v2", "sha256", "cc", "dd", "rest"),
        put(cache, "index-v5", "aa", "bb", "rest"),
        put(cache, "tmp", "file"),
    ]
    (cache / "tmp" / "dir").mkdir()
    put(cache, "tmp", "dir", "inner")
    kept = [
        put(cache, "content-v2", "sha512", "aa", "shallow"),
        put(cache, "index-v5", "aa", "shallow"),
        put(cache, "other-v1", "aa", "bb", "rest"),
        put(cache, "top-file"),
    ]
    result = nights(home, now, root=cache)
    assert result.returncode == 0, result.stderr
    assert not any(p.exists() for p in gone)
    assert not (cache / "tmp" / "dir").exists()
    assert all(p.exists() for p in kept)
    assert "deleted 5 units" in result.stderr
    assert str(gone[0]) not in result.stderr  # log_units is off


def test_tmp_entries_reaped(home, tmp_path, now):
    cache = tmp_path / "_cacache"
    file = put(cache, "tmp", "aaaa")
    directory = put(cache, "tmp", "bbbb", "inner").parent
    first = chore(home, now, root=cache)
    assert first.returncode == 0, first.stderr
    assert file.exists() and directory.exists()
    middle = chore(home, now + 1 * DAY, root=cache)
    assert middle.returncode == 0 and file.exists() and directory.exists()
    last = chore(home, now + 3 * DAY, root=cache)
    assert last.returncode == 0, last.stderr
    assert not file.exists() and not directory.exists()
    assert (cache / "tmp").is_dir()


@pytest.mark.parametrize("name", ["content-v2", "index-v5", "tmp"])
def test_symlinked_bucket_skipped_and_warned_once(home, tmp_path, now, name):
    cache = tmp_path / "_cacache"
    cache.mkdir()
    target = tmp_path / "elsewhere"
    parts = {
        "content-v2": ("sha512", "aa", "bb", "rest"),
        "index-v5": ("aa", "bb", "rest"),
        "tmp": ("rest",),
    }[name]
    stale = put(target, *parts)
    (cache / name).symlink_to(target)
    result = nights(home, now, root=cache)
    assert result.returncode == 0, result.stderr
    assert stale.exists()
    assert result.stderr.count(f"{cache / name} is a symlink") == 1


def test_symlinked_root_is_followed_and_a_symlink_below_it_is_skipped(home, tmp_path, now):
    real = tmp_path / "elsewhere"
    stale = put(real, "index-v5", "aa", "bb", "rest")
    kept = put(tmp_path / "other", "sha512", "aa", "bb", "rest")
    (real / "content-v2").symlink_to(tmp_path / "other")
    root = tmp_path / "_cacache"
    root.symlink_to(real)
    result = nights(home, now, root=root)
    assert result.returncode == 0, result.stderr
    assert not stale.exists() and kept.exists()
    assert f"{root} resolves to {real}" in result.stderr
    assert result.stderr.count(f"{real / 'content-v2'} is a symlink") == 1


@pytest.mark.parametrize("what", ["cache", "_cacache"])
def test_symlinked_npm_cache_or_cacache_from_npm_is_followed(home, tmp_path, now, what):
    real = tmp_path / "real"
    cache = tmp_path / "npm-cache"
    if what == "cache":
        stale = put(real, "_cacache", "index-v5", "aa", "bb", "rest")
        link = cache
        cache.symlink_to(real)
    else:
        stale = put(real, "index-v5", "aa", "bb", "rest")
        link = cache / "_cacache"
        cache.mkdir()
        link.symlink_to(real)
    fake = naming_tool(tmp_path / "bin" / "npm", "npm", cache)
    result = nights(home, now, exe=fake.path)
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert f"{link} resolves to {real}" in result.stderr
    assert "is a symlink, so" not in result.stderr


def test_missing_root_is_no_error(home, tmp_path, now):
    assert nights(home, now, root=tmp_path / "nope").returncode == 0


def test_root_key_runs_no_npm(home, tmp_path, now):
    cache = tmp_path / "_cacache"
    stale = put(cache, "index-v5", "aa", "bb", "rest")
    fake = naming_tool(tmp_path / "bin" / "npm", "npm", Answer(code=3))
    result = nights(home, now, root=cache, exe=fake.path)
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    assert fake.calls == []


def test_missing_failing_and_odd_npm_are_errors(home, tmp_path, now):
    cache = home / DEFAULT_CACHE / "_cacache"
    unit = put(cache, "index-v5", "aa", "bb", "rest")
    answers = {
        "failing": Answer(code=3),
        "silent": Answer("\n"),
        "relative": Answer("relative/path\n"),
    }
    bad = [tmp_path / "nope"]
    bad += [
        naming_tool(tmp_path / name / "npm", "npm", answer).path for name, answer in answers.items()
    ]
    for exe in bad:
        for at in (now, now + 3 * DAY):
            result = chore(home, at, exe=exe)
            assert result.returncode == 1, (exe, result.stderr)
    assert unit.exists()


def test_relative_root_is_an_error(home, tmp_path, now):
    result = chore(home, now, root="relative")
    assert result.returncode == 1
