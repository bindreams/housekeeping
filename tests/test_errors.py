import os
from pathlib import Path

from housekeeping.errors import Errors


def test_a_second_error_for_a_path_is_not_counted():
    errors = Errors()
    assert errors.add("first", Path("/a")) is True
    assert errors.add("second", Path("/a")) is False
    assert errors.add("first", Path("/a")) is False
    assert errors == ["first"]


def test_an_error_without_a_path_is_never_a_repeat():
    errors = Errors()
    assert errors.add("one") and errors.add("two") and errors.add("three", None)
    assert errors == ["one", "two", "three"]


def test_the_path_may_be_a_str_bytes_or_a_path_like():
    errors = Errors()
    assert errors.add("a", "/a")
    assert not errors.add("b", b"/a")
    assert not errors.add("c", Path("/a"))
    assert not errors.add("d", os.fspath(Path("/a")))
    assert errors == ["a"]


def test_an_object_that_is_no_path_is_never_a_repeat():
    errors = Errors()
    assert errors.add("a", 5) and errors.add("b", 5)
    assert len(errors) == 2


def test_an_announcing_record_logs_each_message_of_a_path_once(capsys):
    errors = Errors(announce=True)
    errors.add("boom", Path("/a"))
    errors.add("boom again", Path("/a"))
    errors.add("boom", Path("/a"))
    errors.add("boom again", Path("/a"))
    assert capsys.readouterr().err == "ERROR: boom\nERROR: boom again\n"
    assert errors == ["boom"]


def test_the_same_message_for_another_path_is_logged_and_counted(capsys):
    errors = Errors(announce=True)
    errors.add("boom", Path("/a"))
    errors.add("boom", Path("/b"))
    assert capsys.readouterr().err == "ERROR: boom\nERROR: boom\n"
    assert errors == ["boom", "boom"]


def test_a_silent_record_does_not_log(capsys):
    Errors().add("boom", Path("/a"))
    assert capsys.readouterr().err == ""


def test_extend_from_a_local_record_does_not_count_the_paths_that_the_target_has():
    target = Errors()
    target.add("earlier", Path("/a"))
    local = Errors()
    local.add("again", Path("/a"))
    local.add("new", Path("/b"))
    local.add("nameless")
    target.extend(local)
    assert target == ["earlier", "new", "nameless"]


def test_extend_from_a_local_record_logs_each_new_message_once(capsys):
    target = Errors(announce=True)
    target.add("earlier", Path("/a"))
    capsys.readouterr()
    local = Errors()
    local.add("earlier", Path("/a"))
    local.add("again", Path("/a"))
    local.add("new", Path("/b"))
    target.extend(local)
    assert capsys.readouterr().err == "ERROR: again\nERROR: new\n"


def test_extend_carries_a_message_that_the_local_record_did_not_count(capsys):
    """The local record counts /a once, but its second message for /a must reach the target."""
    local = Errors()
    local.add("read failed", Path("/a"))
    local.add("delete failed", Path("/a"))
    target = Errors(announce=True)
    target.extend(local)
    assert target == ["read failed"]
    assert capsys.readouterr().err == "ERROR: read failed\nERROR: delete failed\n"


def test_extend_from_plain_messages_adds_them_all():
    target = Errors()
    target.extend(["x", "x"])
    assert target == ["x", "x"]
