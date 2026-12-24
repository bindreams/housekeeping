import os

import conftest
import pytest
from conftest import program

from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool

ECHO_MARK = "import os; print(f\"[{os.environ.get('MARK', '')}]\")"


def test_tool_override_and_path(tmp_path, monkeypatch):
    on_path = program(tmp_path / "bin" / "fake-tool", "")
    other = program(tmp_path / "other" / "fake-tool", "")
    monkeypatch.setenv("PATH", str(on_path.parent))
    assert tool("fake-tool") == on_path
    assert tool("fake-tool", str(other)) == other


def test_tool_not_found_names_config_key(monkeypatch):
    monkeypatch.setenv("PATH", "")
    with pytest.raises(ToolNotFound) as info:
        tool("no-such-tool")
    assert "no-such-tool" in str(info.value)
    assert info.value.key == "executable"
    assert "executable" in str(info.value)


def test_missing_override_is_not_found(tmp_path, monkeypatch):
    on_path = program(tmp_path / "bin" / "fake-tool", "")
    monkeypatch.setenv("PATH", str(on_path.parent))
    missing = str(tmp_path / "missing")
    with pytest.raises(ToolNotFound) as info:
        tool("fake-tool", missing)
    assert info.value.name == "fake-tool"
    assert missing in str(info.value)
    assert "override" in str(info.value)


def test_run_tool_puts_exe_dir_first(tmp_path, monkeypatch):
    exe = program(
        tmp_path / "bin" / "fake-tool",
        "import os; print(os.environ['PATH']); print(os.environ['MARK'])",
    )
    monkeypatch.setenv("PATH", "/usr/bin")
    result = run_tool(exe, env={**os.environ, "MARK": "m"})
    path, mark = result.stdout.splitlines()
    assert path.split(os.pathsep)[0] == str(exe.parent)
    assert "/usr/bin" in path
    assert mark == "m"


def test_run_tool_raises_on_failure(tmp_path):
    exe = program(tmp_path / "fake-tool", "import sys; print('oops', file=sys.stderr); sys.exit(3)")
    with pytest.raises(ToolFailed) as info:
        run_tool(exe, "a", "b")
    assert info.value.stderr.strip() == "oops"
    assert info.value.command == [str(exe), "a", "b"]
    assert "oops" in str(info.value)
    assert "fake-tool" in str(info.value)


def test_run_tool_empty_env_is_not_replaced(tmp_path, monkeypatch):
    exe = program(tmp_path / "bin" / "fake-tool", ECHO_MARK)
    monkeypatch.setenv("MARK", "inherited")
    result = run_tool(exe, env={})
    assert result.stdout.strip() == "[]"


def test_run_tool_inherits_environ_by_default(tmp_path, monkeypatch):
    exe = program(tmp_path / "bin" / "fake-tool", ECHO_MARK)
    monkeypatch.setenv("MARK", "inherited")
    assert run_tool(exe).stdout.strip() == "[inherited]"


def test_run_tool_survives_invalid_utf8(tmp_path):
    exe = program(tmp_path / "fake-tool", "import os; os.write(1, b'\\xff\\n')")
    assert run_tool(exe).stdout == "\ufffd\n"


@pytest.mark.windows
@pytest.mark.parametrize("name", ["a&b", "a(b)", "a^b", "a b&c"])
def test_a_batch_file_runs_from_a_directory_with_any_name(tmp_path, name):
    """cmd.exe parses the command line of a batch file, and Python quotes only a space."""
    exe = tmp_path / name / "npm.cmd"
    exe.parent.mkdir()
    exe.write_text("@echo %1 %2\n")
    assert run_tool(exe, "config", "get").stdout.strip() == "config get"


def test_tool_failed_message(tmp_path):
    exe = program(tmp_path / "dir with space" / "fake-tool", "raise SystemExit(4)")
    with pytest.raises(ToolFailed) as info:
        run_tool(exe, "a b")
    assert info.value.returncode == 4
    message = str(info.value)
    assert "'a b'" in message
    assert "'" + str(exe) + "'" in message
    assert "4" in message
    assert not message.endswith("\n")


def test_tool_does_not_inherit_stdin(tmp_path):
    exe = program(tmp_path / "bin" / "reader", "import sys; print(sys.stdin.read(), end='')")
    with conftest.stdin_with(b"from the parent"):
        assert run_tool(exe).stdout == ""
