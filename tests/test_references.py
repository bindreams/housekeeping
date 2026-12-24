import errno
import os
from types import SimpleNamespace

import pytest
from conftest import answer_lookups, on_data_volume, set_times, unlistable

from housekeeping import platform
from housekeeping.errors import Errors
from housekeeping.references import Archives, Doubt, UvCache, is_environment, unless_in_doubt


def make_ctx():
    errors = Errors()
    return SimpleNamespace(errors=errors, fail=errors.add)


@pytest.fixture
def uv(tmp_path):
    root = tmp_path / "uv"
    (root / "archive-v0" / "a1" / "inner").mkdir(parents=True)
    (root / "archive-v0" / "a2").mkdir()
    (root / "wheels-v7" / "x").mkdir(parents=True)
    return root


def link(path, target):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


# archive_of -----


def test_archive_of_names_the_archive_for_an_absolute_or_a_relative_link(uv):
    archives = Archives(uv)
    absolute = link(uv / "wheels-v7" / "x" / "abs", uv / "archive-v0" / "a1")
    relative = link(uv / "wheels-v7" / "x" / "rel", "../../archive-v0/a2")
    assert archives.archive_of(absolute) == uv / "archive-v0" / "a1"
    assert archives.archive_of(relative) == uv / "archive-v0" / "a2"


def test_archive_of_a_link_to_a_path_inside_an_archive_is_that_archive(uv):
    deep = link(uv / "wheels-v7" / "x" / "deep", uv / "archive-v0" / "a1" / "inner")
    assert Archives(uv).archive_of(deep) == uv / "archive-v0" / "a1"


def test_archive_of_a_link_with_a_trailing_slash(uv):
    slash = link(uv / "wheels-v7" / "x" / "s", f"{uv}/archive-v0/a1/")
    assert Archives(uv).archive_of(slash) == uv / "archive-v0" / "a1"


def test_archive_of_a_link_to_a_dot_or_dotdot_name_resolves_it(uv):
    up = link(uv / "wheels-v7" / "x" / "up", uv / "archive-v0" / "a1" / "inner" / "..")
    dot = link(uv / "wheels-v7" / "x" / "dot", uv / "archive-v0" / "a1" / ".")
    bucket = link(uv / "wheels-v7" / "x" / "bucket", uv / "archive-v0" / "a1" / "..")
    archives = Archives(uv)
    assert archives.archive_of(up) == uv / "archive-v0" / "a1"
    assert archives.archive_of(dot) == uv / "archive-v0" / "a1"
    assert archives.archive_of(bucket) is None


@pytest.mark.parametrize("target", ["archive-v0", "archive-v0/../wheels-v7", "elsewhere", "."])
def test_archive_of_a_link_that_names_no_archive_is_none(uv, target):
    path = link(uv / "wheels-v7" / "x" / "p", uv / target)
    assert Archives(uv).archive_of(path) is None


def test_archive_of_a_bucket_that_is_not_an_archive_bucket_is_none(uv):
    (uv / "wheels-v7" / "x" / "f").mkdir()
    path = link(uv / "wheels-v7" / "x" / "p", uv / "wheels-v7" / "x" / "f")
    assert Archives(uv).archive_of(path) is None


def test_archive_of_a_dangling_link_still_names_its_archive(uv):
    path = link(uv / "wheels-v7" / "x" / "p", uv / "archive-v0" / "gone" / "data")
    assert Archives(uv).archive_of(path) == uv / "archive-v0" / "gone"


def test_archive_of_a_path_that_is_no_symlink_is_none(uv):
    assert Archives(uv).archive_of(uv / "archive-v0" / "a1") is None


def test_archive_of_a_readlink_error_is_raised(uv, monkeypatch):
    path = link(uv / "wheels-v7" / "x" / "p", uv / "archive-v0" / "a1")

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, "boom")

    monkeypatch.setattr(os, "readlink", fail)
    with pytest.raises(OSError, match="boom"):
        Archives(uv).archive_of(path)


@pytest.mark.posix
def test_archive_of_a_target_behind_a_directory_that_may_not_be_searched_is_an_error(uv, tmp_path):
    """A link behind it may lead to an archive."""
    hidden = tmp_path / "hidden"
    link(hidden / "alias", uv / "archive-v0")
    path = link(uv / "wheels-v7" / "x" / "p", hidden / "alias" / "a1")
    assert Archives(uv).archive_of(path) == uv / "archive-v0" / "a1"
    with unlistable(hidden), pytest.raises(PermissionError):
        Archives(uv).archive_of(path)


def test_archive_of_a_loop_of_links_is_none(uv):
    loop = link(uv / "wheels-v7" / "x" / "loop", uv / "wheels-v7" / "x" / "loop" / "y")
    assert Archives(uv).archive_of(loop) is None


def test_archive_of_resolves_the_real_path_of_the_target_and_of_the_root(tmp_path):
    real = tmp_path / "real" / "uv"
    (real / "archive-v0" / "a1").mkdir(parents=True)
    (real / "wheels-v7" / "x").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real")
    through_alias = link(real / "wheels-v7" / "x" / "p", alias / "uv" / "archive-v0" / "a1")
    assert Archives(real).archive_of(through_alias) == real / "archive-v0" / "a1"
    assert Archives(alias / "uv").archive_of(through_alias) == alias / "uv" / "archive-v0" / "a1"


@pytest.mark.macos
@pytest.mark.parametrize("spelled", ["root", "target"])
def test_references_spelled_by_the_data_volume_count(uv, tmp_path, spelled):
    held = uv / "archive-v0" / "a1"
    (held / "file").write_text("x")
    root, named = (on_data_volume(uv), held) if spelled == "root" else (uv, on_data_volume(held))
    environment = root / "environments-v2" / "env"
    link(environment / "directory", named)
    link(environment / "file", named / "file")
    link(uv / "wheels-v7" / "x" / "link", named)
    pointer(uv / "wheels-v7" / "x" / "text", "archive-v0/a2")
    archives = [root / "archive-v0" / name for name in ("a1", "a2")]
    listed = UvCache([root / "wheels-v7"], [environment], archives=archives)
    found = Archives(root).in_uv_cache(listed)
    assert {path.name: len(links) for path, links in found.items()} == {"a1": 3, "a2": 1}


# walk -----


def test_walk_records_each_archive_with_its_links(uv):
    one = link(uv / "wheels-v7" / "x" / "one", uv / "archive-v0" / "a1")
    two = link(uv / "wheels-v7" / "x" / "sub" / "two", uv / "archive-v0" / "a1")
    three = link(uv / "wheels-v7" / "x" / "three", uv / "archive-v0" / "a2")
    found = Archives(uv).walk([uv / "wheels-v7"])
    assert {k: sorted(v) for k, v in found.items()} == {
        uv / "archive-v0" / "a1": sorted([one, two]),
        uv / "archive-v0" / "a2": [three],
    }


def test_walk_covers_every_bucket_and_adds_to_into(uv):
    (uv / "sdists-v9" / "y").mkdir(parents=True)
    link(uv / "wheels-v7" / "x" / "one", uv / "archive-v0" / "a1")
    link(uv / "sdists-v9" / "y" / "two", uv / "archive-v0" / "a2")
    archives = Archives(uv)
    into = {}
    assert archives.walk([uv / "wheels-v7", uv / "sdists-v9"], into=into) is into
    assert set(into) == {uv / "archive-v0" / "a1", uv / "archive-v0" / "a2"}
    link(uv / "wheels-v7" / "x" / "three", uv / "archive-v0" / "a1")
    archives.walk([uv / "wheels-v7"], into=into)
    assert len(into[uv / "archive-v0" / "a1"]) == 3  # added, not replaced


def test_walk_never_enters_a_directory_symlink(uv, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    link(elsewhere / "p", uv / "archive-v0" / "a1")
    link(uv / "wheels-v7" / "x" / "dir", elsewhere)
    entered = []
    with pytest.raises(Doubt, match="dir is a symlink that points outside the archives"):
        Archives(uv).walk([uv / "wheels-v7"])
    found = Archives(uv).walk([uv / "wheels-v7"], other=entered.append)
    assert found == {} and entered == [uv / "wheels-v7" / "x" / "dir"]


def test_walk_hands_a_link_that_names_no_archive_to_other(uv, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("x")
    skipped = link(uv / "wheels-v7" / "x" / "p", outside)
    got = []
    assert Archives(uv).walk([uv / "wheels-v7"], other=got.append) == {}
    assert got == [skipped]


def test_walk_without_other_makes_a_link_outside_the_archives_a_doubt(uv, tmp_path):
    link(uv / "wheels-v7" / "x" / "p", tmp_path / "outside")
    with pytest.raises(Doubt, match="is a symlink that points outside the archives"):
        Archives(uv).walk([uv / "wheels-v7"])


def test_walk_lets_other_raise(uv, tmp_path):
    link(uv / "wheels-v7" / "x" / "p", tmp_path / "outside")

    def other(path):
        raise Doubt(f"my doubt about {path.name}")

    with pytest.raises(Doubt, match="my doubt about p"):
        Archives(uv).walk([uv / "wheels-v7"], other=other)


def test_walk_skips_what_has_gone(uv):
    gone = uv / "wheels-v7" / "x"
    link(gone / "p", uv / "archive-v0" / "a1")
    kept = link(uv / "wheels-v7" / "y" / "p", uv / "archive-v0" / "a2")
    assert Archives(uv).walk([uv / "wheels-v7"], gone={gone}) == {uv / "archive-v0" / "a2": [kept]}


@pytest.mark.parametrize(
    "name",
    [
        ".housekeeping-trash",
        ".housekeeping-trash-0123456789abcdef",
        ".housekeeping-trash-0123456789abcdef-claimed",
    ],
)
def test_walk_skips_a_trash_dir_and_a_sibling(uv, tmp_path, name):
    own = uv / "wheels-v7" / "x" / name
    link(own / "p", uv / "archive-v0" / "a1")
    link(own / "q", tmp_path / "outside")  # would be a doubt
    own.chmod(0)  # would be an error
    try:
        assert Archives(uv).walk([uv / "wheels-v7"]) == {}
    finally:
        own.chmod(0o755)
    link(uv / "wheels-v7" / ".housekeeping-trash-0" / "p", uv / "archive-v0" / "a2")
    assert set(Archives(uv).walk([uv / "wheels-v7" / ".housekeeping-trash-0"])) == {
        uv / "archive-v0" / "a2"
    }


def test_walk_does_not_follow_a_link_to_an_archive_into_it(uv):
    (uv / "archive-v0" / "a1" / "inner" / "p").symlink_to("/nowhere")  # would be a doubt inside
    link(uv / "wheels-v7" / "x" / "p", uv / "archive-v0" / "a1")
    assert set(Archives(uv).walk([uv / "wheels-v7"])) == {uv / "archive-v0" / "a1"}


def test_a_link_from_an_archive_into_the_same_archive_does_not_count(uv):
    top = uv / "archive-v0" / "a1"
    link(top / "inner" / "relative", "../data")
    link(top / "inner" / "absolute", top)
    link(top / "dangling", "nothing")
    held = link(top / "inner" / "other", uv / "archive-v0" / "a2")
    same_id = link(top / "inner" / "bucket", uv / "archive-v1" / "a1")
    others = []
    assert Archives(uv).walk([top], other=others.append) == {
        uv / "archive-v0" / "a2": [held],
        uv / "archive-v1" / "a1": [same_id],
    }
    assert others == []


def test_walk_raises_the_os_error_of_a_directory_it_cannot_read(uv):
    hidden = uv / "wheels-v7" / "x" / "hidden"
    hidden.mkdir()
    with unlistable(hidden), pytest.raises(PermissionError):
        Archives(uv).walk([uv / "wheels-v7"])


def test_walk_of_a_missing_top_raises_the_os_error(uv):
    with pytest.raises(FileNotFoundError):
        Archives(uv).walk([uv / "nope"])


def test_walk_of_a_deep_tree_does_not_recurse(uv):
    deep = uv / "wheels-v7"
    for _ in range(40):
        deep = deep / "d"
    deep.mkdir(parents=True)
    link(deep / "p", uv / "archive-v0" / "a1")
    assert set(Archives(uv).walk([uv / "wheels-v7"])) == {uv / "archive-v0" / "a1"}


# Pointer files: what uv writes on Windows. The rule is the same on every platform -----


def pointer(path, text="archive-v0/a1"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


@pytest.mark.parametrize("length", [16, 21, 24])
def test_a_pointer_file_names_its_archive(uv, length):
    name = "aZ09-_" + "x" * (length - 6)
    path = pointer(uv / "wheels-v7" / "x" / "p", f"archive-v0/{name}")
    archives = Archives(uv)
    assert archives.archive_of(path) == uv / "archive-v0" / name  # also when it is missing
    assert archives.walk([uv / "wheels-v7"], files=True) == {uv / "archive-v0" / name: [path]}


def test_a_link_and_a_pointer_file_to_one_archive_are_both_found(uv):
    one = link(uv / "wheels-v7" / "x" / "one", uv / "archive-v0" / "a1")
    two = pointer(uv / "wheels-v7" / "x" / "two")
    found = Archives(uv).walk([uv / "wheels-v7"], files=True)
    assert found == {uv / "archive-v0" / "a1": [one, two]}


def test_walk_reads_no_file_unless_it_is_told_to(uv):
    pointer(uv / "wheels-v7" / "x" / "p", "no pointer")
    assert Archives(uv).walk([uv / "wheels-v7"]) == {}


@pytest.mark.parametrize(
    "text",
    [
        "archive-v0/..", "archive-v0/.", "archive-v0/a/b", "archive-v0/", "archive-v0", "",
        "other", "archive-v0/a1\n", "\ufeffarchive-v0/a1", "archive-v/a1", "archive-v\u0661/a1",
        "archive-v0/\u00e4", "archive-v0\\a1", "archive-v0/a1 ",
        "archive-v0/" + "a" * 54,
    ],
)  # fmt: skip
def test_a_file_that_is_no_valid_pointer_is_a_doubt_with_its_name(uv, text):
    path = pointer(uv / "wheels-v7" / "x" / "half", text)
    archives = Archives(uv)
    with pytest.raises(Doubt) as doubt:
        archives.archive_of(path)
    assert str(path) in str(doubt.value)
    with pytest.raises(Doubt) as doubt:
        archives.walk([uv / "wheels-v7"], files=True)
    assert str(path) in str(doubt.value)
    other = []
    good = pointer(uv / "wheels-v7" / "x" / "z")
    found = archives.walk([uv / "wheels-v7"], files=True, other=other.append)
    assert other == [path] and found == {uv / "archive-v0" / "a1": [good]}


def test_a_pointer_file_of_64_bytes_is_read(uv):
    name = "a" * 53
    path = pointer(uv / "wheels-v7" / "x" / "p", f"archive-v0/{name}")
    assert path.stat().st_size == 64
    assert Archives(uv).archive_of(path) == uv / "archive-v0" / name


SKIPPED = [
    ".DS_Store", ".git", ".lock", ".gitignore", "a.lock", "a.whl", "x.HTTP", "a.rev",
    "a.msgpack",
]  # fmt: skip


@pytest.mark.parametrize("name", SKIPPED)
def test_a_file_with_a_name_that_no_pointer_has_is_not_read(uv, name):
    path = pointer(uv / "wheels-v7" / "x" / name, "no pointer")
    with unlistable(path):
        assert Archives(uv).archive_of(path) is None
        assert Archives(uv).walk([uv / "wheels-v7"], files=True) == {}


@pytest.mark.parametrize("name", ["a.lock", ".hidden", "a.whl"])
def test_a_directory_with_a_name_that_no_pointer_has_is_entered(uv, name):
    path = pointer(uv / "wheels-v7" / "x" / name / "p")
    assert Archives(uv).archive_of(path) == uv / "archive-v0" / "a1"
    assert set(Archives(uv).walk([uv / "wheels-v7"], files=True)) == {uv / "archive-v0" / "a1"}


def check_that_only_links_count(uv, top):
    text = pointer(top / "deep" / "text", "no pointer")
    beside = pointer(top / "text", "no pointer")
    held = link(top / "deep" / "link", uv / "archive-v0" / "a1")
    archives = Archives(uv)
    with unlistable(text), unlistable(beside):
        assert archives.archive_of(text) is None and archives.archive_of(beside) is None
        found = archives.walk([uv / top.relative_to(uv).parts[0]], files=True)
    assert found == {uv / "archive-v0" / "a1": [held]}


# `<rev>` is a revision: uv unpacks a source distribution into `src` there.
SOURCES = [
    "pypi/foo/1.0/rev/src",
    "pypi/src/1.0/rev/src",
    "index/h/foo/1.0/rev/src",
    "index/h/src/1.0/rev/src",
    "url/h/rev/src",
    "path/h/rev/src",
    "editable/h/rev/src",
    "git/h/sha/src",
]


@pytest.mark.parametrize("place", SOURCES)
def test_in_an_unpacked_source_distribution_only_links_count(uv, place):
    check_that_only_links_count(uv, uv / "sdists-v9" / place)


@pytest.mark.parametrize("bucket", ["wheels-v7", "sdists-v9", "environments-v2"])
def test_a_stray_venv_mark_hides_no_pointer_below_it(uv, bucket):
    """uv puts no venv there: `in_uv_cache` gets each one apart, and reads no file in it."""
    path = pointer(uv / bucket / "pypi" / "foo" / "p")
    mark = pointer(uv / bucket / "pypi" / "pyvenv.cfg", "home = x")
    archives, strays = Archives(uv), []
    assert archives.archive_of(path) == uv / "archive-v0" / "a1"
    found = archives.walk([uv / bucket], files=True, other=strays.append)
    assert found == {uv / "archive-v0" / "a1": [path]} and strays == [mark]


@pytest.mark.parametrize(
    "place",
    [
        "wheels-v7/pypi/src",
        "wheels-v7/index/h/src",
        "wheels-v7/git/h/sha/src",
        "sdists-v9/pypi/src/1.0/rev",
        "sdists-v9/index/h/src/1.0/rev",
    ],
)
def test_a_pointer_of_a_package_with_the_name_src_is_found(uv, place):
    path = pointer(uv / place / "p")
    archives = Archives(uv)
    assert archives.archive_of(path) == uv / "archive-v0" / "a1"
    assert archives.walk([uv / path.relative_to(uv).parts[0]], files=True) == {
        uv / "archive-v0" / "a1": [path]
    }


def test_a_root_below_a_src_directory_or_in_a_venv_changes_nothing(tmp_path):
    root = tmp_path / "src" / "uv"
    pointer(tmp_path / "src" / "pyvenv.cfg", "home = x")
    path = pointer(root / "wheels-v7" / "x" / "p")
    assert Archives(root).archive_of(path) == root / "archive-v0" / "a1"
    assert set(Archives(root).walk([root / "wheels-v7"], files=True)) == {
        root / "archive-v0" / "a1"
    }


@pytest.mark.parametrize("place", ["x/p", "p"])
def test_a_pointer_file_that_cannot_be_read_is_an_os_error(uv, place):
    path = pointer(uv / "wheels-v7" / place)
    ignored = []
    with unlistable(path):
        with pytest.raises(OSError):
            Archives(uv).archive_of(path)
        with pytest.raises(OSError):
            Archives(uv).walk([uv / "wheels-v7"], files=True, other=ignored.append)
    assert ignored == []


def test_reading_a_pointer_file_is_no_use_of_it(uv):
    path = pointer(uv / "wheels-v7" / "x" / "p")
    set_times(path, (1_000_000_000, 1_500_000_000))  # any read moves an atime behind the mtime
    before = os.lstat(path).st_atime_ns
    archives = Archives(uv)
    assert archives.archive_of(path) == uv / "archive-v0" / "a1"
    archives.walk([uv / "wheels-v7"], files=True)
    assert os.lstat(path).st_atime_ns == before


@pytest.mark.posix  # FIFO
def test_a_fifo_is_neither_read_nor_a_doubt(uv):
    path = uv / "wheels-v7" / "x" / "p"
    os.mkfifo(path)
    assert Archives(uv).archive_of(path) is None
    assert Archives(uv).walk([uv / "wheels-v7"], files=True) == {}


# outside -----


@pytest.mark.parametrize("target", ["", "inner", "file"])
@pytest.mark.parametrize("top", ["hooks", "uv/archive-v0/a2"])
def test_a_link_that_reaches_an_archive_through_another_link_is_a_doubt(uv, tmp_path, target, top):
    (uv / "archive-v0" / "a1" / "file").write_text("x")
    named = uv / "archive-v0" / "a1" / target
    alias = tmp_path / "alias"
    alias.symlink_to(named, target_is_directory=target != "file")
    path = link(tmp_path / top / "lib" / "p", alias)
    archives = Archives(uv)
    assert archives.archive_of(path) is None
    with pytest.raises(Doubt) as doubt:
        archives.outside(tmp_path / top)(path)
    assert str(path) in str(doubt.value) and str(uv / "archive-v0" / "a1") in str(doubt.value)


def test_a_link_that_comes_back_into_its_own_archive_through_another_link_is_no_doubt(uv, tmp_path):
    top = uv / "archive-v0" / "a1"
    (top / "file").write_text("x")
    alias = link(tmp_path / "alias", top)
    check = Archives(uv).outside(top)
    check(link(top / "directory", alias))
    check(link(tmp_path / "to-file", top / "file"))


def test_a_link_through_another_link_to_no_archive_is_no_doubt(uv, tmp_path):
    outside = tmp_path / "interpreter"
    outside.write_text("x")
    check = Archives(uv).outside(tmp_path / "hooks")
    check(link(tmp_path / "hooks" / "python", link(tmp_path / "alias", outside)))
    gone = link(tmp_path / "gone", uv / "archive-v0" / "a1" / "missing")
    check(link(tmp_path / "hooks" / "dangling", gone))


def test_a_loop_of_links_is_an_os_error(uv, tmp_path):
    """Where such a link leads is not known, so the walk must not go on without it."""
    one, two = tmp_path / "hooks" / "one", tmp_path / "hooks" / "two"
    link(one, two)
    link(two, one)
    with pytest.raises(OSError) as raised:
        Archives(uv).outside(tmp_path / "hooks")(one)
    assert raised.value.errno == errno.ELOOP


PLACES = ["", "archive-v0", "archive-v0/a1", "archive-v0/a1/inner", "wheels-v7/x"]


@pytest.mark.parametrize("place", PLACES)
def test_a_link_to_a_directory_of_the_cache_by_a_second_mount_is_a_doubt(
    uv, tmp_path, monkeypatch, place
):
    """A test may not mount, so `second` only answers a lookup as the root does."""
    second = tmp_path / "second"
    (second / place).mkdir(parents=True)
    path = link(tmp_path / "hooks" / "p", second / place)
    check = Archives(uv).outside(tmp_path / "hooks")
    check(path)
    real, mount = platform.lstat, os.path.realpath(second)
    monkeypatch.setattr(
        platform, "lstat", lambda each: real(uv if os.fspath(each) == mount else each)
    )
    with pytest.raises(Doubt) as doubt:
        check(path)
    assert str(path) in str(doubt.value)


@pytest.mark.macos
@pytest.mark.parametrize("place", PLACES)
def test_a_link_by_nofollow_is_a_doubt_only_if_it_leads_into_the_cache(uv, tmp_path, place):
    """A second name that realpath keeps, for a real lookup. The kernel opens no link through it."""
    check = Archives(uv).outside(tmp_path / "hooks")
    check(link(tmp_path / "hooks" / "beside", f"/.nofollow{os.path.realpath(tmp_path)}"))
    path = link(tmp_path / "hooks" / "p", f"/.nofollow{os.path.realpath(uv / place)}")
    with pytest.raises(Doubt) as doubt:
        check(path)
    assert str(path) in str(doubt.value)


# is_environment -----


@pytest.mark.parametrize("mark", ["CACHEDIR.TAG", "pyvenv.cfg"])
def test_a_directory_with_one_mark_is_an_environment(tmp_path, mark):
    (tmp_path / "file").write_text("x")
    (tmp_path / "below").mkdir()
    (tmp_path / "below" / mark).write_text("x")
    assert not is_environment(tmp_path)
    (tmp_path / mark).write_text("x")
    assert is_environment(tmp_path)


@pytest.mark.posix  # mode bits: a directory that can be listed but not searched
def test_marks_that_cannot_be_looked_up_are_an_os_error(tmp_path):
    with unlistable(tmp_path, 0o600), pytest.raises(PermissionError):
        is_environment(tmp_path)


# check_names -----


def test_check_names_accepts_a_listed_archive_and_a_dangling_link(uv):
    archives = Archives(uv)
    found = {uv / "archive-v0" / "a1": [], uv / "archive-v0" / "gone": []}
    archives.check_names(found, [uv / "archive-v0" / "a1", uv / "archive-v0" / "a2"])


@pytest.mark.posix  # on Windows two paths that differ in case are equal
def test_check_names_makes_an_archive_that_exists_under_another_name_a_doubt(uv, monkeypatch):
    answer_lookups(monkeypatch, "A1", exists=True)
    found = {uv / "archive-v0" / "A1": []}
    with pytest.raises(Doubt, match="A1 exists, but no archive directory has exactly that name"):
        Archives(uv).check_names(found, [uv / "archive-v0" / "a1"])


# unless_in_doubt -----


def test_unless_in_doubt_returns_the_value(capsys):
    ctx = make_ctx()
    assert unless_in_doubt(ctx, "uv", lambda: {"a"}) == {"a"}
    assert capsys.readouterr().err == "" and ctx.errors == []


def test_a_doubt_is_one_warning_and_none(capsys):
    def scan():
        raise Doubt("because")

    ctx = make_ctx()
    assert unless_in_doubt(ctx, "uv", scan) is None
    err = capsys.readouterr().err
    assert err.count("the archive references are unknown") == 1
    assert "WARNING: uv: the archive references are unknown, so no archive goes: because" in err
    assert ctx.errors == []


def test_an_os_error_is_one_error_and_none(capsys):
    def scan():
        raise OSError(errno.EIO, "boom")

    ctx = make_ctx()
    assert unless_in_doubt(ctx, "prek", scan) is None
    assert len(ctx.errors) == 1
    assert ctx.errors[0].startswith(
        "prek: the archive references are unknown, so no archive goes: "
    )
    assert "boom" in ctx.errors[0] and capsys.readouterr().err == ""


def test_another_error_is_not_swallowed():
    def scan():
        raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        unless_in_doubt(make_ctx(), "uv", scan)


def test_an_os_error_for_a_path_that_was_reported_is_not_reported_again(tmp_path):
    ctx = make_ctx()

    def scan():
        raise OSError(errno.EACCES, "Permission denied", str(tmp_path / "bucket"))

    assert unless_in_doubt(ctx, "demo", scan) is None
    assert unless_in_doubt(ctx, "demo", scan) is None
    assert len(ctx.errors) == 1 and str(tmp_path / "bucket") in ctx.errors[0].replace("\\\\", "\\")


def test_an_os_error_without_a_path_is_always_reported():
    ctx = make_ctx()

    def scan():
        raise OSError(errno.EIO, "boom")

    unless_in_doubt(ctx, "demo", scan)
    unless_in_doubt(ctx, "demo", scan)
    assert len(ctx.errors) == 2
