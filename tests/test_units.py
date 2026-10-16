import pytest

from housekeeping.units import Group, at_depth, children, key


def make(root, *names):
    for name in names:
        path = root / name
        if name.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")


def test_skip_and_dirs_only(tmp_path):
    root = tmp_path / "root"
    make(root, "a/", "b/", "keep.txt", "skipme/")
    assert children(root) == [root / n for n in ("a", "b", "keep.txt", "skipme")]
    assert children(root, dirs_only=True, skip=["skip*"]) == [root / "a", root / "b"]
    other = tmp_path / "other"
    make(other, "v1/pkg/", "v1/.tmp/", "v2/pkg/", "v2/file")
    assert at_depth(other, 2, dirs_only=True, skip=[".tmp"]) == [
        other / "v1" / "pkg",
        other / "v2" / "pkg",
    ]
    assert at_depth(other, 2, skip=["v1"]) == [other / "v2" / "file", other / "v2" / "pkg"]
    assert at_depth(other, 2, skip=["v[1]*"]) == [other / "v2" / "file", other / "v2" / "pkg"]
    assert at_depth(other, 2, skip=["pkg"]) == [other / "v1" / ".tmp", other / "v2" / "file"]


def test_unit_discovery_never_descends_through_symlink(tmp_path):
    outside = tmp_path / "outside"
    make(outside, "inner/", "f")
    root = tmp_path / "root"
    make(root, "real/inner/")
    (root / "link").symlink_to(outside)
    assert at_depth(root, 1) == [root / "link", root / "real"]
    assert at_depth(root, 2) == [root / "real" / "inner"]
    deep = tmp_path / "deep"
    make(deep, "d/")
    (deep / "d" / "link").symlink_to(outside)
    assert at_depth(deep, 2) == [deep / "d" / "link"]
    assert at_depth(deep, 2, dirs_only=True) == []


def test_missing_root_gives_no_units(tmp_path):
    assert children(tmp_path / "none") == []
    assert at_depth(tmp_path / "none", 3) == []
    (tmp_path / "file").write_text("x")
    assert children(tmp_path / "file") == []


def test_key_encoding(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    assert key(first) == str(first)
    assert key(Group((first, second))) == str(first)
    assert key("opaque") == "opaque"


def test_empty_group_is_rejected():
    with pytest.raises(ValueError):
        Group(())


def test_unreadable_subdirectory_is_reported_and_skipped(tmp_path, capsys):
    root = tmp_path / "root"
    make(root, "open/pkg/", "shut/pkg/")
    (root / "shut").chmod(0)
    errors: list[str] = []
    try:
        found = at_depth(root, 2, errors=errors)
    finally:
        (root / "shut").chmod(0o755)
    assert found == [root / "open" / "pkg"]
    assert len(errors) == 1 and "shut" in errors[0]
    assert "ERROR" in capsys.readouterr().err
    assert at_depth(root, 2) == [root / "open" / "pkg", root / "shut" / "pkg"]
