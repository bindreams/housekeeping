import os
import stat
from pathlib import Path

import conftest
import pytest

from housekeeping.tools import ToolFailed, ToolNotFound, run_tool, tool


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_tool_override_and_path(tmp_path, monkeypatch):
    on_path = _script(tmp_path / "bin" / "fake-tool", "")
    other = _script(tmp_path / "other" / "fake-tool", "")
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
    on_path = _script(tmp_path / "bin" / "fake-tool", "")
    monkeypatch.setenv("PATH", str(on_path.parent))
    missing = str(tmp_path / "missing")
    with pytest.raises(ToolNotFound) as info:
        tool("fake-tool", missing)
    assert info.value.name == "fake-tool"
    assert missing in str(info.value)
    assert "override" in str(info.value)


def test_run_tool_puts_exe_dir_first(tmp_path, monkeypatch):
    exe = _script(tmp_path / "bin" / "fake-tool", 'echo "$PATH"; echo "$MARK"\n')
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    result = run_tool(exe, env={**os.environ, "MARK": "m"})
    path, mark = result.stdout.splitlines()
    assert path.split(os.pathsep)[0] == str(exe.parent)
    assert "/usr/bin" in path
    assert mark == "m"


def test_run_tool_raises_on_failure(tmp_path):
    exe = _script(tmp_path / "fake-tool", "echo oops >&2\nexit 3\n")
    with pytest.raises(ToolFailed) as info:
        run_tool(exe, "a", "b")
    assert info.value.stderr.strip() == "oops"
    assert info.value.command == [str(exe), "a", "b"]
    assert "oops" in str(info.value)
    assert "fake-tool" in str(info.value)


def test_run_tool_empty_env_is_not_replaced(tmp_path, monkeypatch):
    exe = _script(tmp_path / "bin" / "fake-tool", 'echo "[$MARK]"\n')
    monkeypatch.setenv("MARK", "inherited")
    result = run_tool(exe, env={})
    assert result.stdout.strip() == "[]"


def test_run_tool_inherits_environ_by_default(tmp_path, monkeypatch):
    exe = _script(tmp_path / "bin" / "fake-tool", 'echo "[$MARK]"\n')
    monkeypatch.setenv("MARK", "inherited")
    assert run_tool(exe).stdout.strip() == "[inherited]"


def test_run_tool_survives_invalid_utf8(tmp_path):
    exe = _script(tmp_path / "fake-tool", "printf '\\377\\n'\n")
    assert run_tool(exe).stdout == "\ufffd\n"


def test_tool_failed_message(tmp_path):
    exe = _script(tmp_path / "dir with space" / "fake-tool", "exit 4\n")
    with pytest.raises(ToolFailed) as info:
        run_tool(exe, "a b")
    assert info.value.returncode == 4
    message = str(info.value)
    assert "'a b'" in message
    assert "'" + str(exe) + "'" in message
    assert "4" in message
    assert not message.endswith("\n")


def test_tool_does_not_inherit_stdin(tmp_path):
    exe = _script(tmp_path / "bin" / "reader", "cat")
    with conftest.stdin_with(b"from the parent"):
        assert run_tool(exe).stdout == ""
