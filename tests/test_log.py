import pytest

from housekeeping import log


@pytest.mark.parametrize("function", [log.debug, log.info, log.warning, log.error])
def test_each_call_writes_one_line_to_stderr(capsys, function):
    function("hello")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert "hello" in captured.err


def test_non_utf8_path_never_crashes_logging(capsys):
    path = b"/cache/\xff\xfe".decode("utf-8", errors="surrogateescape")
    log.error(f"cannot remove {path}")
    assert "\\udcff" in capsys.readouterr().err


def test_a_newline_in_the_message_stays_on_one_line(capsys):
    log.warning("first\nsecond\rthird")
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert "\r" not in err
    assert "first\\nsecond\\rthird" in err
