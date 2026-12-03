import os
from pathlib import Path
from typing import NoReturn

import pytest
from blocking import raised_without_blocking
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope import refs as refs_module
from gitscope.errors import GitFormatError
from gitscope.limits import Limits
from gitscope.refs import is_valid_ref_name, read_refs

PROPERTY = settings(max_examples=100, deadline=None)
ONE = "1" * 40
TWO = "2" * 40
THREE = "3" * 40


def _write(path: Path, text: str) -> None:
    """Write ``text`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")


def _git_dir(tmp_path: Path, head: str = "ref: refs/heads/main\n") -> Path:
    """Create a git directory with the given ``HEAD`` and an empty ``refs/``."""
    git_dir = tmp_path / ".git"
    (git_dir / "refs").mkdir(parents=True)
    _write(git_dir / "HEAD", head)
    return git_dir


def _chain(git_dir: Path, hops: int) -> None:
    """Make ``HEAD`` start a chain of ``hops`` symbolic refs that ends at an object id."""
    _write(git_dir / "HEAD", "ref: refs/heads/l1\n")
    for level in range(1, hops):
        _write(git_dir / "refs" / "heads" / f"l{level}", f"ref: refs/heads/l{level + 1}\n")
    _write(git_dir / "refs" / "heads" / f"l{hops}", f"{ONE}\n")


def test_loose_ref_overrides_packed_ref(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"{ONE} refs/heads/main\n{TWO} refs/heads/other\n")
    _write(git_dir / "refs" / "heads" / "main", f"{THREE}\n")

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/heads/main": THREE, "refs/heads/other": TWO}
    assert refs.head == THREE


def test_packed_refs_record_peeled_tags(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(
        git_dir / "packed-refs",
        "# pack-refs with: peeled fully-peeled sorted \n"
        f"{ONE} refs/heads/main\n"
        f"{TWO} refs/tags/v1\n"
        f"^{THREE}\n",
    )

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/heads/main": ONE, "refs/tags/v1": TWO}
    assert refs.peeled == {"refs/tags/v1": THREE}


def test_loose_override_drops_packed_peel_line(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"{TWO} refs/tags/v1\n^{THREE}\n")
    _write(git_dir / "refs" / "tags" / "v1", f"{ONE}\n")

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/tags/v1": ONE}
    assert refs.peeled == {}


def test_symbolic_head_resolves_through_loose_branch(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "main", f"{ONE}\n")

    refs = read_refs(git_dir)

    assert refs.head == ONE
    assert refs.head_target == "refs/heads/main"


def test_unborn_symbolic_head_has_no_oid(tmp_path: Path) -> None:
    refs = read_refs(_git_dir(tmp_path))

    assert refs.head is None
    assert refs.head_target == "refs/heads/main"
    assert refs.refs == {}


def test_detached_head_holds_object_id(tmp_path: Path) -> None:
    refs = read_refs(_git_dir(tmp_path, head=f"{TWO}\n"))

    assert refs.head == TWO
    assert refs.head_target is None


def test_symbolic_head_follows_packed_branch(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"{ONE} refs/heads/main\n")

    refs = read_refs(git_dir)

    assert refs.head == ONE


def test_symbolic_chain_of_five_levels_resolves(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _chain(git_dir, hops=5)

    refs = read_refs(git_dir)

    assert refs.head == ONE
    assert refs.refs["refs/heads/l1"] == ONE


def test_symbolic_chain_deeper_than_five_levels_is_rejected(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _chain(git_dir, hops=6)

    with pytest.raises(GitFormatError, match="longer than 5"):
        read_refs(git_dir)


def test_symbolic_loop_is_rejected(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "a", "ref: refs/heads/b\n")
    _write(git_dir / "refs" / "heads" / "b", "ref: refs/heads/a\n")

    with pytest.raises(GitFormatError):
        read_refs(git_dir)


def test_dangling_symbolic_ref_is_omitted(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "alias", "ref: refs/heads/missing\n")

    refs = read_refs(git_dir)

    assert "refs/heads/alias" not in refs.refs


def test_invalid_ref_names_are_skipped(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    for name in ("bad..name", ".hidden", "topic.lock", "with space", "tilde~1", "trailing."):
        _write(git_dir / "refs" / "heads" / name, f"{ONE}\n")
    _write(git_dir / "refs" / "heads" / "ok", f"{TWO}\n")

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/heads/ok": TWO}


def test_invalid_names_in_packed_refs_are_skipped_with_their_peel_lines(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(
        git_dir / "packed-refs",
        f"{ONE} refs/heads/bad..name\n^{THREE}\n{TWO} refs/tags/v1\n^{THREE}\n",
    )

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/tags/v1": TWO}
    assert refs.peeled == {"refs/tags/v1": THREE}


def test_symlink_escaping_git_dir_is_ignored(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    outside = tmp_path / "outside"
    _write(outside / "ref", f"{ONE}\n")
    _write(outside / "packed", f"{TWO} refs/heads/ghost\n")
    (git_dir / "refs" / "heads").mkdir()
    os.symlink(outside / "ref", git_dir / "refs" / "heads" / "evil")
    os.symlink(outside, git_dir / "refs" / "remotes")
    os.symlink(outside / "packed", git_dir / "packed-refs")

    refs = read_refs(git_dir)

    assert refs.refs == {}


def test_symlink_inside_git_dir_is_followed(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "main", f"{ONE}\n")
    os.symlink(git_dir / "refs" / "heads" / "main", git_dir / "refs" / "heads" / "alias")

    refs = read_refs(git_dir)

    assert refs.refs == {"refs/heads/alias": ONE, "refs/heads/main": ONE}


def test_head_symlink_outside_git_dir_is_missing(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    (git_dir / "refs").mkdir(parents=True)
    _write(tmp_path / "elsewhere", "ref: refs/heads/main\n")
    os.symlink(tmp_path / "elsewhere", git_dir / "HEAD")

    with pytest.raises(GitFormatError, match="HEAD is missing"):
        read_refs(git_dir)


def test_missing_head_is_an_error(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    (git_dir / "refs").mkdir(parents=True)

    with pytest.raises(GitFormatError, match="HEAD is missing"):
        read_refs(git_dir)


def test_malformed_loose_ref_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "main", "not an object id\n")

    with pytest.raises(GitFormatError, match="neither"):
        read_refs(git_dir)


def test_symbolic_ref_with_invalid_target_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path, head="ref: ../../etc/passwd\n")

    with pytest.raises(GitFormatError, match="invalid target"):
        read_refs(git_dir)


def test_peel_line_without_ref_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"^{THREE}\n")

    with pytest.raises(GitFormatError, match="does not follow a ref"):
        read_refs(git_dir)


def test_repeated_peel_line_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"{TWO} refs/tags/v1\n^{THREE}\n^{THREE}\n")

    with pytest.raises(GitFormatError, match="does not follow a ref"):
        read_refs(git_dir)


def test_malformed_packed_refs_line_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", "zz refs/heads/main\n")

    with pytest.raises(GitFormatError, match="malformed line"):
        read_refs(git_dir)


def test_too_many_refs_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    for name in ("a", "b", "c"):
        _write(git_dir / "refs" / "heads" / name, f"{ONE}\n")

    with pytest.raises(GitFormatError, match="more than 2 refs"):
        read_refs(git_dir, limits=Limits(max_ref_count=2))


def test_refs_at_the_limit_are_accepted(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    for name in ("a", "b"):
        _write(git_dir / "refs" / "heads" / name, f"{ONE}\n")

    refs = read_refs(git_dir, limits=Limits(max_ref_count=2))

    assert sorted(refs.refs) == ["refs/heads/a", "refs/heads/b"]


def test_refs_directory_with_too_many_entries_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    # With max_ref_count=1 the walk may visit 10 entries; invalid names still count,
    # and the "heads" directory itself is one entry, so eleven files exceed the cap.
    for index in range(11):
        _write(git_dir / "refs" / "heads" / f"x{index}.lock", f"{ONE}\n")

    with pytest.raises(GitFormatError, match="more than 10 entries"):
        read_refs(git_dir, limits=Limits(max_ref_count=1))


def test_refs_directory_at_the_entry_limit_is_accepted(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    # The "heads" directory is the tenth visited entry together with these nine files.
    for index in range(9):
        _write(git_dir / "refs" / "heads" / f"x{index}.lock", f"{ONE}\n")

    refs = read_refs(git_dir, limits=Limits(max_ref_count=1))

    assert refs.refs == {}


def test_unlistable_refs_directory_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "refs" / "heads" / "main", f"{ONE}\n")

    def refuse(path: str | os.PathLike[str]) -> NoReturn:
        raise PermissionError(f"denied: {path}")

    monkeypatch.setattr(refs_module.os, "scandir", refuse)

    with pytest.raises(GitFormatError, match="cannot list refs"):
        read_refs(git_dir)


class _FakeEntry:
    """A ``os.DirEntry`` stand-in that is always a file."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.path = name

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return False


class _EndlessListing:
    """A directory listing that never runs out, counting how far it is read."""

    def __init__(self) -> None:
        self.reads = 0

    def __enter__(self) -> "_EndlessListing":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def __iter__(self) -> "_EndlessListing":
        return self

    def __next__(self) -> _FakeEntry:
        self.reads += 1
        if self.reads > 1000:
            raise AssertionError("listing was read past the entry cap")
        return _FakeEntry(f"ref{self.reads}")


def test_loose_ref_directory_over_the_entry_cap_is_rejected(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    for index in range(11):
        _write(git_dir / "refs" / "heads" / f"topic{index}", f"{ONE}\n")

    with pytest.raises(GitFormatError, match="holds more than 10 entries"):
        read_refs(git_dir, limits=Limits(max_ref_count=1))


def test_loose_walk_stops_reading_a_listing_at_the_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _git_dir(tmp_path)
    listing = _EndlessListing()
    monkeypatch.setattr(refs_module.os, "scandir", lambda path: listing)

    with pytest.raises(GitFormatError, match="holds more than 10 entries"):
        read_refs(git_dir, limits=Limits(max_ref_count=1))

    assert listing.reads == 11


def test_git_dir_with_a_symlink_loop_is_a_format_error(tmp_path: Path) -> None:
    first = tmp_path / "a"
    second = tmp_path / "b"
    os.symlink(second, first)
    os.symlink(first, second)

    with pytest.raises(GitFormatError, match="cannot resolve the git directory"):
        read_refs(first)


def test_oversized_packed_refs_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    limits = Limits(max_ref_count=1)
    cap = 2 * 4096 * (limits.max_ref_count + 1)
    _write(git_dir / "packed-refs", "#" * (cap + 1))

    with pytest.raises(GitFormatError, match="larger than"):
        read_refs(git_dir, limits=limits)


def test_overlong_packed_refs_line_is_an_error(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    _write(git_dir / "packed-refs", f"{ONE} refs/heads/{'a' * 4096}\n")

    with pytest.raises(GitFormatError, match="too long"):
        read_refs(git_dir)


@pytest.mark.parametrize(
    "name",
    [
        "refs/heads/main",
        "refs/tags/v1.2.3",
        "refs/heads/feature/topic-1",
        "refs/heads/ünïcode",
        "refs/heads/a.lockx",
    ],
)
def test_valid_ref_names_are_accepted(name: str) -> None:
    assert is_valid_ref_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "main",
        "refs/heads/",
        "/refs/heads/main",
        "refs//heads/main",
        "refs/heads/.hidden",
        "refs/heads/a..b",
        "refs/heads/a.lock",
        "refs/heads/a@{1}",
        "refs/heads/a.",
        "refs/heads/a b",
        "refs/heads/a~1",
        "refs/heads/a^",
        "refs/heads/a:b",
        "refs/heads/a?",
        "refs/heads/a*",
        "refs/heads/a[0]",
        "refs\\heads\\main",
        "refs/heads/a\tb",
        "refs/heads/a\x7f",
        "refs/heads/\udcff",
        "refs/heads/" + "a" * 1025,
    ],
)
def test_invalid_ref_names_are_rejected(name: str) -> None:
    assert not is_valid_ref_name(name)


_NAME_ALPHABET = st.sampled_from(list("ab./-_~^:?*[\\ @{}.lock\t"))


@PROPERTY
@given(st.lists(_NAME_ALPHABET, max_size=30).map("".join))
def test_accepted_names_have_no_forbidden_pattern(text: str) -> None:
    name = f"refs/{text}"
    if is_valid_ref_name(name):
        assert ".." not in name
        assert "@{" not in name
        assert not name.endswith(".")
        for part in name.split("/"):
            assert part
            assert not part.startswith(".")
            assert not part.endswith(".lock")
        assert not any(char in " ~^:?*[\\\t" for char in name)


def test_fifo_in_place_of_a_loose_ref_is_rejected_without_blocking(tmp_path: Path) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / "refs" / "heads").mkdir()
    os.mkfifo(git_dir / "refs" / "heads" / "topic")

    error = raised_without_blocking(lambda: read_refs(git_dir))

    assert isinstance(error, GitFormatError)
    assert "not a regular file" in str(error)


@pytest.mark.parametrize("name", ["HEAD", "packed-refs"])
def test_fifo_in_place_of_a_root_file_is_rejected_without_blocking(
    tmp_path: Path, name: str
) -> None:
    git_dir = _git_dir(tmp_path)
    (git_dir / name).unlink(missing_ok=True)
    os.mkfifo(git_dir / name)

    error = raised_without_blocking(lambda: read_refs(git_dir))

    assert isinstance(error, GitFormatError)
    assert f"{name} is not a regular file" in str(error)
