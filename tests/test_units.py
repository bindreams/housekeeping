import pytest

from housekeeping.errors import Errors
from housekeeping.units import Group, at_depth, children, key, resolve_root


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


def test_symlink_above_the_target_depth_is_warned_once_per_run(tmp_path, capsys):
    outside = tmp_path / "outside"
    make(outside, "inner/")
    root = tmp_path / "root"
    make(root, "real/inner/")
    (root / "link").symlink_to(outside)
    at_depth(root, 2)
    at_depth(root, 2, dirs_only=True)
    err = capsys.readouterr().err
    assert err.count(f"WARNING: {root / 'link'} is a symlink, so the chore skips it") == 1
    assert err.count(" is a symlink") == 1


def test_symlink_dropped_by_dirs_only_is_warned(tmp_path, capsys):
    outside = tmp_path / "outside"
    make(outside, "inner/")
    root = tmp_path / "root"
    make(root, "real/", "file")
    (root / "dirlink").symlink_to(outside)
    (root / "filelink").symlink_to(root / "file")
    assert children(root, dirs_only=True) == [root / "real"]
    err = capsys.readouterr().err
    assert f"{root / 'dirlink'} is a symlink, so the chore skips it" in err
    assert f"{root / 'filelink'} is a symlink, so the chore skips it" in err
    assert err.count(" is a symlink") == 2


def test_symlink_unit_and_skipped_name_give_no_warning(tmp_path, capsys):
    outside = tmp_path / "outside"
    make(outside, "inner/")
    root = tmp_path / "root"
    make(root, "real/")
    (root / "link").symlink_to(outside)
    (root / "skipme").symlink_to(outside)
    assert children(root, skip=["skipme"]) == [root / "link", root / "real"]
    assert at_depth(root, 2, skip=["link", "skipme"]) == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "own",
    [
        ".housekeeping-trash",
        ".housekeeping-trash-0123456789abcdef",
        ".housekeeping-trash-0123456789abcdef-claimed",
    ],
)
def test_a_trash_dir_and_a_sibling_are_never_listed(tmp_path, capsys, own):
    root = tmp_path / "root"
    make(root, f"{own}/a/", f"a/{own}/", "a/b/")
    (root / "c").mkdir()
    (root / "c" / own).symlink_to(tmp_path)
    assert children(root) == children(root, dirs_only=True) == [root / "a", root / "c"]
    assert at_depth(root, 2) == at_depth(root, 2, dirs_only=True) == [root / "a" / "b"]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "name",
    [
        ".housekeeping-trash-", ".housekeeping-trash-0123456789abcde",
        ".housekeeping-trash-0123456789abcdef0", ".housekeeping-trash-0123456789ABCDEF",
        ".housekeeping-trash-0123456789abcdef-claimed2", ".housekeeping-trash-claimed",
        "0123456789abcdef-claimed", ".housekeeping-trash2", ".Housekeeping-trash", pytest.param(".housekeeping-trash\n", marks=pytest.mark.posix),
        pytest.param(".housekeeping-trash-0123456789abcdef\n", marks=pytest.mark.posix), "x.housekeeping-trash-0123456789abcdef",
    ],
)  # fmt: skip
def test_a_name_that_only_resembles_one_of_housekeeping_is_listed(tmp_path, name):
    (tmp_path / "root" / name).mkdir(parents=True)
    assert children(tmp_path / "root") == [tmp_path / "root" / name]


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


@pytest.mark.posix
def test_unreadable_subdirectory_is_reported_and_skipped(tmp_path, capsys):
    root = tmp_path / "root"
    make(root, "open/pkg/", "shut/pkg/")
    (root / "shut").chmod(0)
    errors = Errors(announce=True)
    try:
        found = at_depth(root, 2, errors=errors)
    finally:
        (root / "shut").chmod(0o755)
    assert found == [root / "open" / "pkg"]
    assert len(errors) == 1 and "shut" in errors[0]
    assert "ERROR" in capsys.readouterr().err
    assert at_depth(root, 2) == [root / "open" / "pkg", root / "shut" / "pkg"]


@pytest.mark.posix
def test_a_directory_that_failed_to_read_is_counted_once_in_one_record(tmp_path, capsys):
    root = tmp_path / "root"
    make(root, "shut/pkg/")
    (root / "shut").chmod(0)
    errors = Errors(announce=True)
    try:
        at_depth(root, 2, errors=errors)
        at_depth(root, 2, errors=errors)
    finally:
        (root / "shut").chmod(0o755)
    assert len(errors) == 1
    assert capsys.readouterr().err.count("ERROR") == 1


@pytest.mark.posix
def test_a_walk_records_every_failure_in_the_list_it_gets(tmp_path):
    """A caller that decides from its own list must see a failure that the run reported before."""
    root = tmp_path / "root"
    make(root, "shut/pkg/")
    (root / "shut").chmod(0)
    run = Errors(announce=True)
    local = Errors()
    try:
        at_depth(root, 2, errors=run)
        at_depth(root, 2, errors=local)
    finally:
        (root / "shut").chmod(0o755)
    assert len(run) == 1 and len(local) == 1
    run.extend(local)
    assert len(run) == 1


def test_resolve_root_follows_a_symlink_and_logs_one_debug_line(tmp_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    middle = tmp_path / "middle"
    middle.symlink_to(real)
    link = tmp_path / "link"
    link.symlink_to(middle)
    assert resolve_root(link) == real
    assert capsys.readouterr().err == f"DEBUG: {link} resolves to {real}\n"


def test_resolve_root_of_a_real_directory_or_a_missing_path_is_silent(tmp_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    assert resolve_root(real) == real
    assert resolve_root(tmp_path / "missing") == tmp_path / "missing"
    assert capsys.readouterr().err == ""


def test_resolve_root_of_a_dangling_symlink_is_its_missing_target(tmp_path, capsys):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "gone")
    assert resolve_root(link) == tmp_path / "gone"
    assert capsys.readouterr().err == f"DEBUG: {link} resolves to {tmp_path / 'gone'}\n"


def test_resolve_root_resolves_a_symlink_in_the_parent_without_a_log(tmp_path, capsys):
    (tmp_path / "real" / "cache").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert resolve_root(tmp_path / "alias" / "cache") == tmp_path / "real" / "cache"
    assert capsys.readouterr().err == ""
