import sys
from pathlib import Path

import pytest

from housekeeping import config
from housekeeping.config import Config, ConfigError, expand

MIB = 1024 * 1024
RELATIVE = ["relative", ".", pytest.param("/no-drive", marks=pytest.mark.windows)]


@pytest.fixture
def home(isolated_env):
    return isolated_env


def write_config(home: Path, text: str) -> None:
    path = home / ".config" / "housekeeping" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_defaults_without_file(home):
    cfg = config.load()
    assert cfg == Config(
        trash_dirs=(home / ".local/state/housekeeping/trash",),
        log_path=home / ".local/state/housekeeping/housekeeping.log",
        log_count=5,
        log_age=None,
        log_size=10 * MIB,
    )
    assert cfg.chore("anything") == {}


def test_xdg_dirs(home, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "s"))
    assert config.config_dir() == home / "c" / "housekeeping"
    assert config.state_dir() == home / "s" / "housekeeping"


def test_trash_dirs_expanded(home):
    write_config(home, "trash-dirs:\n  - ~/a\n  - ${HOME}/b\n")
    assert config.load().trash_dirs == (home / "a", home / "b")


def test_shell_style_expansion(home, monkeypatch):
    monkeypatch.setenv("A", "val")
    assert expand("${A}") == "val"
    assert expand("${A:-x}") == "val"
    monkeypatch.setenv("A", "")
    assert expand("${A}") == ""
    assert expand("${A:-x}") == "x"
    monkeypatch.delenv("A")
    assert expand("${A:-x}") == "x"
    monkeypatch.setenv("A", "~/q")
    assert expand("${A}") == f"{home}/q"
    assert expand("~/z") == f"{home}/z"


@pytest.mark.windows
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (r"\\server\share\x", r"\\server\share\x"),
        (r"\\localhost\C$\x", r"\\localhost\C$\x"),
        (r"C:\a\${VAR}\b", r"C:\a\D:\v\\w\b"),
        (r"C:\a\${UNSET_VAR:-\\s\t}\b", r"C:\a\\\s\t\b"),
        (r"${UNSET_VAR:-${UNSET_VAR:-\\s\C$\}}", "\\\\s\\C$\\"),
        (r"C:\$Recycle.Bin\$${VAR}", r"C:\$Recycle.Bin\$D:\v\\w"),
        ("C:\\cache\\", "C:\\cache\\"),
        ("${VAR}$", r"D:\v\\w$"),
    ],
)
def test_a_backslash_is_a_separator_on_windows(monkeypatch, value, expected):
    monkeypatch.setenv("VAR", r"D:\v\\w")
    assert expand(value) == expected


@pytest.mark.windows
def test_a_home_with_a_backslash_is_expanded(home):
    assert expand(r"~\x") == f"{home}\\x"


@pytest.mark.windows
@pytest.mark.parametrize("quote", ["", "'"])
def test_a_share_can_be_written_in_the_file(home, quote):
    path = r"\\localhost\C$\trash"
    write_config(home, f"trash-dirs:\n  - {quote}{path}{quote}\n")
    assert config.load().trash_dirs == (Path(path),)


@pytest.mark.posix
def test_a_backslash_escapes_on_posix(monkeypatch):
    monkeypatch.setenv("VAR", "v")
    assert expand(r"/a\${VAR}/\\b/$VAR") == r"/a${VAR}/\b/v"


def test_chore_section_expanded_deeply(home):
    write_config(
        home,
        "chores:\n  tool:\n    dir: ~/x\n    list: [~/y, {k: '${HOME}/z'}]\n    n: 3\n",
    )
    assert config.load().chore("tool") == {
        "dir": f"{home}/x",
        "list": [f"{home}/y", {"k": f"{home}/z"}],
        "n": 3,
    }


def test_yaml_12_no_is_a_string(home):
    write_config(home, "chores:\n  tool:\n    flag: no\n    other: yes\n")
    assert config.load().chore("tool") == {"flag": "no", "other": "yes"}


def test_invalid_yaml_reports_line(home):
    write_config(home, "log:\n  path: ok\ntrash-dirs: [a\nchores: 1\n")
    with pytest.raises(ConfigError, match="line 4"):
        config.load()


def test_deeply_nested_yaml_is_a_config_error(home):
    write_config(home, "a: " + "[" * 200000)
    path = home / ".config" / "housekeeping" / "config.yaml"
    with pytest.raises(ConfigError) as raised:
        config.load()
    assert str(raised.value) == f"{path} is not valid YAML: it is nested too deeply."


@pytest.mark.parametrize("entry", ["''", "relative/dir", "${UNSET_VAR}", "~x_no_such_user/a"])
def test_empty_or_relative_trash_dir_rejected(home, entry):
    write_config(home, f"trash-dirs:\n  - {entry}\n")
    with pytest.raises(ConfigError, match="trash-dirs"):
        config.load()


def test_log_defaults_and_units(home):
    cfg = config.load()
    assert (cfg.log_count, cfg.log_age, cfg.log_size) == (5, None, 10 * MIB)

    write_config(home, "log:\n  rotate: {count: 3, age: 30d, size: 500K}\n")
    cfg = config.load()
    assert (cfg.log_count, cfg.log_age, cfg.log_size) == (3, 30 * 86400, 500 * 1024)


def test_log_numbers_and_null(home):
    write_config(home, "log:\n  rotate: {age: 90, size: 2048}\n")
    cfg = config.load()
    assert (cfg.log_age, cfg.log_size) == (90, 2048)

    write_config(home, "log:\n  rotate: {age: 1w, size: null}\n")
    cfg = config.load()
    assert (cfg.log_age, cfg.log_size) == (7 * 86400, None)


def test_log_invalid_unit_rejected(home):
    write_config(home, "log:\n  rotate: {size: lots}\n")
    with pytest.raises(ConfigError, match="size"):
        config.load()


def test_log_path_null(home):
    write_config(home, "log:\n  path: null\n")
    assert config.load().log_path is None


def test_log_path_expanded(home):
    write_config(home, "log:\n  path: ~/h.log\n")
    assert config.load().log_path == home / "h.log"


def test_cache_dir_per_platform(home, monkeypatch):
    if sys.platform == "darwin":
        assert config.cache_dir() == home / "Library" / "Caches"
    elif sys.platform == "win32":
        assert config.cache_dir() == home / "AppData" / "Local"
    else:
        assert config.cache_dir() == home / ".cache"
        monkeypatch.setenv("XDG_CACHE_HOME", str(home / "xc"))
        assert config.cache_dir() == home / "xc"


@pytest.mark.parametrize("value", [None, ""])
def test_a_variable_that_is_not_set_or_empty_names_no_path(monkeypatch, value):
    monkeypatch.delenv("SOME_DIR", raising=False)
    if value is not None:
        monkeypatch.setenv("SOME_DIR", value)
    assert config.absolute_from_env("SOME_DIR") is None


def test_a_variable_with_an_absolute_path(monkeypatch, tmp_path):
    monkeypatch.setenv("SOME_DIR", str(tmp_path))
    assert config.absolute_from_env("SOME_DIR") == tmp_path


@pytest.mark.parametrize(
    "value", ["relative", ".", "~/x", pytest.param("/no-drive", marks=pytest.mark.windows)]
)
def test_a_variable_with_a_relative_path_is_an_error_that_names_it(monkeypatch, value):
    monkeypatch.setenv("SOME_DIR", value)
    with pytest.raises(ValueError) as raised:
        config.absolute_from_env("SOME_DIR")
    assert str(raised.value) == f"SOME_DIR must be an absolute path, not {value!r}."


@pytest.mark.parametrize(
    "value", ["''", "${UNSET_VAR}", "rel.log", "123", "[a, b]", "{a: b}", "true"]
)
def test_invalid_log_path_rejected(home, value):
    write_config(home, f"log:\n  path: {value}\n")
    with pytest.raises(ConfigError, match=r"log\.path"):
        config.load()


@pytest.mark.parametrize("bad", ["${A", "${A:?msg}", "${}"])
def test_bad_expansion_in_trash_dirs_and_log_path(home, bad):
    write_config(home, f"trash-dirs:\n  - '{bad}'\n")
    with pytest.raises(ConfigError, match="trash-dirs"):
        config.load()
    write_config(home, f"log:\n  path: '{bad}'\n")
    with pytest.raises(ConfigError, match=r"log\.path"):
        config.load()


@pytest.mark.parametrize("bad", ["${A", "${A:?msg}"])
def test_bad_expansion_in_chore_section(home, bad):
    write_config(home, f"chores:\n  tool:\n    dir: [fine, '{bad}']\n")
    with pytest.raises(ConfigError, match=r"chores\.tool\.dir"):
        config.load().chore("tool")


@pytest.mark.parametrize("count", ["-1", "1.5", "'3'", "true", ".inf", ".nan"])
def test_invalid_log_count_rejected(home, count):
    write_config(home, f"log:\n  rotate: {{count: {count}}}\n")
    with pytest.raises(ConfigError, match="count"):
        config.load()


def test_log_count_zero_allowed(home):
    write_config(home, "log:\n  rotate: {count: 0}\n")
    assert config.load().log_count == 0


@pytest.mark.parametrize("key", ["size", "age"])
@pytest.mark.parametrize(
    "value", ["0", "-1", "-5", ".inf", "-.inf", ".nan", "'0'", "'-1K'", "true"]
)
def test_invalid_log_size_and_age_rejected(home, key, value):
    write_config(home, f"log:\n  rotate: {{{key}: {value}}}\n")
    with pytest.raises(ConfigError, match=key):
        config.load()


def test_log_size_below_one_byte_rejected(home):
    write_config(home, "log:\n  rotate: {size: 0.5}\n")
    with pytest.raises(ConfigError, match="size"):
        config.load()


@pytest.mark.parametrize("section", ["5", "[a]", "'text'", "false", "0"])
def test_chore_section_must_be_a_mapping(home, section):
    write_config(home, f"chores:\n  tool: {section}\n")
    with pytest.raises(ConfigError, match=r"chores\.tool"):
        config.load().chore("tool")


def test_chore_section_null_is_empty(home):
    write_config(home, "chores:\n  tool:\n")
    assert config.load().chore("tool") == {}


def test_config_file_read_as_utf8(home, monkeypatch):
    write_config(home, "chores:\n  tool:\n    name: caf\u00e9\n")
    original = Path.read_text
    seen = []

    def spy(self, *args, **kwargs):
        seen.append(kwargs.get("encoding"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    assert config.load().chore("tool") == {"name": "caf\u00e9"}
    assert seen == ["utf-8"]


@pytest.mark.parametrize("as_text", [False, True])
def test_huge_log_age_rejected(home, as_text):
    digits = "9" * 400
    write_config(home, f"log:\n  rotate: {{age: {f"'{digits} w'" if as_text else digits}}}\n")
    with pytest.raises(ConfigError, match="age"):
        config.load()


@pytest.mark.parametrize("as_text", [False, True])
def test_huge_log_size_is_a_plain_int(home, as_text):
    digits = "9" * 400
    write_config(home, f"log:\n  rotate: {{size: {f"'{digits}'" if as_text else digits}}}\n")
    assert config.load().log_size == int(digits)


# Inputs that once escaped as a traceback -----


def test_huge_yaml_integer_is_a_config_error(home):
    write_config(home, f"log:\n  rotate: {{count: {'9' * 5000}}}\n")
    with pytest.raises(ConfigError, match="config.yaml"):
        config.load()


def test_non_utf8_file_is_a_config_error(home):
    write_config(home, "")
    (home / ".config" / "housekeeping" / "config.yaml").write_bytes(b"log: \xff\xfe\n")
    with pytest.raises(ConfigError, match="UTF-8"):
        config.load()


def test_directory_as_file_is_a_config_error(home):
    (home / ".config" / "housekeeping" / "config.yaml").mkdir(parents=True)
    with pytest.raises(ConfigError, match="cannot read"):
        config.load()


@pytest.mark.posix
def test_unreadable_file_is_a_config_error(home):
    write_config(home, "log: {}\n")
    path = home / ".config" / "housekeeping" / "config.yaml"
    path.chmod(0)
    try:
        with pytest.raises(ConfigError, match="cannot read"):
            config.load()
    finally:
        path.chmod(0o644)


@pytest.mark.parametrize(
    "text, where",
    [
        ('log:\n  path: "/a\\0b"\n', r"log\.path"),
        ('trash-dirs:\n  - "/a\\0b"\n', r"trash-dirs"),
    ],
)
def test_nul_in_a_path_is_a_config_error(home, text, where):
    write_config(home, text)
    with pytest.raises(ConfigError, match=where):
        config.load()


def test_nul_in_a_chore_value_is_a_config_error(home):
    write_config(home, 'chores:\n  tool:\n    dir: "/a\\0b"\n')
    with pytest.raises(ConfigError, match=r"chores\.tool\.dir"):
        config.load().chore("tool")


def test_relative_xdg_dirs_are_ignored(home, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel/config")
    monkeypatch.setenv("XDG_STATE_HOME", "rel/state")
    assert config.config_dir() == home / ".config" / "housekeeping"
    assert config.state_dir() == home / ".local/state" / "housekeeping"


@pytest.mark.parametrize("value", RELATIVE)
def test_a_home_that_is_not_absolute_is_an_error(tmp_path, monkeypatch, value):
    """Also when nothing of housekeeping is in it: a chore looks for the caches there."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setenv("USERPROFILE" if sys.platform == "win32" else "HOME", value)
    with pytest.raises(ConfigError, match="home directory"):
        config.load()


@pytest.mark.windows  # POSIX asks the password database, which names a home here
def test_an_unknown_home_is_an_error(monkeypatch):
    for name in ("USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="home directory"):
        config.load()


@pytest.mark.windows
def test_a_path_without_a_drive_is_not_absolute(home, monkeypatch):
    """`os.path.isabs` allows it on Python 3.12, and Windows takes it from the current drive."""
    monkeypatch.setenv("XDG_STATE_HOME", "/no-drive")
    assert config.state_dir() == home / ".local/state" / "housekeeping"
    write_config(home, "trash-dirs:\n  - /no-drive\n")
    with pytest.raises(ConfigError, match="trash-dirs"):
        config.load()
    write_config(home, "log:\n  path: /no-drive\n")
    with pytest.raises(ConfigError, match=r"log\.path"):
        config.load()
