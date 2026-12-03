import os
import random
import zlib
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NoReturn

import pytest
from blocking import raised_without_blocking
from deltagen import make_delta
from hypothesis import given, settings
from hypothesis import strategies as st
from packgen import FullObject, PackItem, RefDelta, index_for, write_pack

from gitscope import repo as repo_module
from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.limits import Limits
from gitscope.objects import ObjectKind, Oid, oid_of
from gitscope.pack import Pack
from gitscope.repo import Repository

PROPERTY = settings(max_examples=30, deadline=None)
AUTHOR = "A <a@example.com> 1700000000 +0000"


def _make_git_dir(root: Path) -> Path:
    """Create an empty ``.git`` directory with the standard layout under ``root``."""
    git_dir = root / ".git"
    (git_dir / "objects" / "pack").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return git_dir


def _write_loose(git_dir: Path, kind: ObjectKind, body: bytes) -> Oid:
    """Store an object as a zlib-compressed loose file and return its id."""
    oid = oid_of(kind, body)
    raw = f"{kind} {len(body)}\0".encode("ascii") + body
    path = git_dir / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return oid


def _install_pack(git_dir: Path, name: str, items: Sequence[tuple[PackItem, Oid]]) -> None:
    """Write ``name.pack`` and ``name.idx`` holding ``items`` in order."""
    pack = write_pack([item for item, _ in items])
    pack_dir = git_dir / "objects" / "pack"
    (pack_dir / f"{name}.pack").write_bytes(pack.data)
    (pack_dir / f"{name}.idx").write_bytes(index_for(pack, [oid for _, oid in items]))


def _blob_items(bodies: Sequence[bytes]) -> list[tuple[PackItem, Oid]]:
    """Wrap blob bodies as full pack items with their ids."""
    return [(FullObject("blob", body), oid_of("blob", body)) for body in bodies]


def _commit_body(tree: Oid, parents: Sequence[Oid] = (), message: str = "msg\n") -> bytes:
    """Build the body of a commit with the given tree and parents."""
    lines = [f"tree {tree}", *(f"parent {parent}" for parent in parents)]
    lines += [f"author {AUTHOR}", f"committer {AUTHOR}", "", message]
    return "\n".join(lines).encode()


def _tag_body(target: Oid, kind: str, name: str) -> bytes:
    """Build the body of an annotated tag."""
    return (f"object {target}\ntype {kind}\ntag {name}\ntagger {AUTHOR}\n\nrelease\n").encode()


def test_open_accepts_work_tree_and_bare_repository(tmp_path: Path) -> None:
    _make_git_dir(tmp_path / "work")
    bare = tmp_path / "bare.git"
    (bare / "objects").mkdir(parents=True)
    (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")

    work_blob = _write_loose(tmp_path / "work" / ".git", "blob", b"work\n")
    bare_blob = _write_loose(bare, "blob", b"bare\n")

    assert Repository.open(tmp_path / "work").read(work_blob).body == b"work\n"
    assert Repository.open(bare).read(bare_blob).body == b"bare\n"


def test_gitdir_file_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / ".git").write_text("gitdir: ../elsewhere\n", encoding="ascii")

    with pytest.raises(GitFormatError, match="not supported"):
        Repository.open(tmp_path / "work")


def test_directory_without_repository_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(GitFormatError, match="not a git repository"):
        Repository.open(tmp_path)


def test_reads_loose_object_and_verifies_it(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"hello\n")

    obj = Repository.open(tmp_path).read(oid)

    assert obj.kind == "blob"
    assert obj.body == b"hello\n"
    assert obj.oid == oid


def test_reads_object_from_pack(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    bodies = [b"first\n", b"second\n"]
    _install_pack(git_dir, "pack-a", _blob_items(bodies))

    repo = Repository.open(tmp_path)

    for body in bodies:
        assert repo.read(oid_of("blob", body)).body == body


def test_missing_object_raises_object_not_found(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"x\n"]))
    repo = Repository.open(tmp_path)

    with pytest.raises(ObjectNotFound):
        repo.read("f" * 40)


def test_empty_repository_reports_missing_object(tmp_path: Path) -> None:
    _make_git_dir(tmp_path)
    repo = Repository.open(tmp_path)

    with pytest.raises(ObjectNotFound):
        repo.read("e" * 40)
    assert list(repo.iter_all_oids()) == []


def test_malformed_object_id_is_rejected(tmp_path: Path) -> None:
    _make_git_dir(tmp_path)

    with pytest.raises(GitFormatError, match="not an object id"):
        Repository.open(tmp_path).read("ABC")


def test_loose_object_stored_under_wrong_name_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"real\n")
    other = "0" * 40
    (git_dir / "objects" / other[:2]).mkdir()
    (git_dir / "objects" / other[:2] / other[2:]).write_bytes(
        (git_dir / "objects" / oid[:2] / oid[2:]).read_bytes()
    )

    with pytest.raises(GitFormatError, match="does not hash"):
        Repository.open(tmp_path).read(other)


def test_commit_tree_and_tag_are_parsed(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    blob = _write_loose(git_dir, "blob", b"content\n")
    tree_body = b"100644 file.txt\0" + bytes.fromhex(blob)
    tree = _write_loose(git_dir, "tree", tree_body)
    commit = _write_loose(git_dir, "commit", _commit_body(tree))
    tag = _write_loose(git_dir, "tag", _tag_body(commit, "commit", "v1"))
    repo = Repository.open(tmp_path)

    parsed_commit = repo.commit(commit)
    assert parsed_commit.oid == commit
    assert parsed_commit.tree == tree
    assert parsed_commit.parents == ()
    assert repo.tree(tree)[0].oid == blob
    assert repo.tree(tree)[0].name == "file.txt"
    assert repo.tag(tag).object == commit
    assert repo.tag(tag).tag == "v1"


def test_typed_accessors_reject_other_kinds(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    blob = _write_loose(git_dir, "blob", b"x\n")
    repo = Repository.open(tmp_path)

    with pytest.raises(GitFormatError, match="is a blob, not a commit"):
        repo.commit(blob)
    with pytest.raises(GitFormatError, match="is a blob, not a tree"):
        repo.tree(blob)
    with pytest.raises(GitFormatError, match="is a blob, not a tag"):
        repo.tag(blob)


def test_peel_returns_commit_unchanged(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    commit = _write_loose(git_dir, "commit", _commit_body(tree))

    assert Repository.open(tmp_path).peel(commit) == commit


def test_peel_follows_nested_tags(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    commit = _write_loose(git_dir, "commit", _commit_body(tree))
    outer = commit
    for level in range(10):
        outer = _write_loose(git_dir, "tag", _tag_body(outer, "tag", f"t{level}"))

    assert Repository.open(tmp_path).peel(outer) == commit


def test_peel_rejects_more_than_ten_nested_tags(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    commit = _write_loose(git_dir, "commit", _commit_body(tree))
    outer = commit
    for level in range(11):
        outer = _write_loose(git_dir, "tag", _tag_body(outer, "tag", f"t{level}"))

    with pytest.raises(GitFormatError, match="longer than 10"):
        Repository.open(tmp_path).peel(outer)


def test_peel_rejects_tag_of_tree(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    tag = _write_loose(git_dir, "tag", _tag_body(tree, "tree", "trees"))

    with pytest.raises(GitFormatError, match="does not peel to a commit"):
        Repository.open(tmp_path).peel(tag)


def test_peel_of_packed_tag_chain(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    commit = _write_loose(git_dir, "commit", _commit_body(tree))
    inner = _tag_body(commit, "commit", "inner")
    outer = _tag_body(oid_of("tag", inner), "tag", "outer")
    inner_oid = oid_of("tag", inner)
    outer_oid = oid_of("tag", outer)
    _install_pack(
        git_dir,
        "pack-tags",
        [(FullObject("tag", inner), inner_oid), (FullObject("tag", outer), outer_oid)],
    )

    assert Repository.open(tmp_path).peel(outer_oid) == commit


def _store_cross_pack_chain(git_dir: Path, bodies: Sequence[bytes]) -> list[Oid]:
    """Store ``bodies`` as blobs, each in its own pack, as a chain of ``REF_DELTA``s.

    Pack ``i`` holds body ``i`` as a delta against body ``i - 1``, which lives in
    another pack, so reading the last body takes ``len(bodies) - 1`` cross-pack hops.
    """
    oids = [oid_of("blob", body) for body in bodies]
    _install_pack(git_dir, "pack-0", _blob_items(bodies[:1]))
    for index in range(1, len(bodies)):
        delta = make_delta(bodies[index - 1], bodies[index])
        item = RefDelta(base=oids[index - 1], delta=delta)
        _install_pack(git_dir, f"pack-{index}", [(item, oids[index])])
    return oids


def _cross_pack_chain(git_dir: Path, length: int) -> list[Oid]:
    """Store ``length + 1`` growing blobs as a cross-pack chain of ``REF_DELTA``s."""
    bodies = [b"base content " * 20]
    for index in range(1, length + 1):
        bodies.append(bodies[-1] + f"step {index}\n".encode())
    return _store_cross_pack_chain(git_dir, bodies)


def test_cross_pack_ref_delta_is_resolved(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oids = _cross_pack_chain(git_dir, length=1)

    obj = Repository.open(tmp_path).read(oids[1])

    assert obj.body == b"base content " * 20 + b"step 1\n"


def test_cross_pack_chain_within_max_delta_depth_resolves(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oids = _cross_pack_chain(git_dir, length=4)

    repo = Repository.open(tmp_path, limits=Limits(max_delta_depth=4))

    assert repo.read(oids[4]).oid == oids[4]


def test_cross_pack_chain_beyond_max_delta_depth_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oids = _cross_pack_chain(git_dir, length=4)

    repo = Repository.open(tmp_path, limits=Limits(max_delta_depth=3))

    with pytest.raises(GitFormatError, match="cross-pack delta chain"):
        repo.read(oids[4])


def test_deltas_alive_across_packs_share_one_budget(tmp_path: Path) -> None:
    # Each delta is about 900 bytes and the budget of a 1000-byte limit is 2032 bytes.
    # Two deltas alive at once fit; three, read through three packs, must not. Each read
    # uses a fresh repository, so that the object cache cannot shorten the chain.
    git_dir = _make_git_dir(tmp_path)
    bodies = [random.Random(index).randbytes(900) for index in range(4)]
    oids = _store_cross_pack_chain(git_dir, bodies)
    limits = Limits(max_object_size=1000)

    assert Repository.open(tmp_path, limits=limits).read(oids[2]).body == bodies[2]
    with pytest.raises(GitFormatError, match="delta budget of its read"):
        Repository.open(tmp_path, limits=limits).read(oids[3])


def test_cross_pack_cycle_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    first, second = "a" * 40, "b" * 40
    delta = make_delta(b"x", b"x")
    _install_pack(git_dir, "pack-a", [(RefDelta(base=second, delta=delta), first)])
    _install_pack(git_dir, "pack-b", [(RefDelta(base=first, delta=delta), second)])

    with pytest.raises(GitFormatError):
        Repository.open(tmp_path).read(first)


def test_fifo_in_place_of_a_loose_object_is_rejected_without_blocking(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = oid_of("blob", b"fifo\n")
    (git_dir / "objects" / oid[:2]).mkdir()
    os.mkfifo(git_dir / "objects" / oid[:2] / oid[2:])
    repo = Repository.open(tmp_path)

    error = raised_without_blocking(lambda: repo.read(oid))

    assert isinstance(error, GitFormatError)
    assert "not a regular file" in str(error)


def test_too_many_packs_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    repo = Repository.open(tmp_path, limits=Limits(max_packs=1))

    with pytest.raises(GitFormatError, match="more than 1 packs"):
        repo.read(oid_of("blob", b"a\n"))


def _pack_bytes(git_dir: Path) -> int:
    """Return the total size of the ``.pack`` files under ``git_dir``."""
    return sum(path.stat().st_size for path in (git_dir / "objects" / "pack").glob("*.pack"))


def test_packs_within_total_byte_budget_are_read(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    repo = Repository.open(tmp_path, limits=Limits(max_total_pack_bytes=_pack_bytes(git_dir)))

    assert repo.read(oid_of("blob", b"b\n")).body == b"b\n"


def test_packs_exceeding_total_byte_budget_are_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    repo = Repository.open(tmp_path, limits=Limits(max_total_pack_bytes=_pack_bytes(git_dir) - 1))

    with pytest.raises(GitFormatError, match="in total"):
        repo.read(oid_of("blob", b"a\n"))


def test_index_without_pack_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    pack = write_pack([FullObject("blob", b"lonely\n")])
    (git_dir / "objects" / "pack" / "pack-x.idx").write_bytes(
        index_for(pack, [oid_of("blob", b"lonely\n")])
    )

    with pytest.raises(GitFormatError, match="cannot read pack-x.pack"):
        Repository.open(tmp_path).read(oid_of("blob", b"lonely\n"))


def test_pack_stored_as_loose_and_packed_is_listed_once(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    packed = b"packed\n"
    loose_only = b"loose\n"
    _install_pack(git_dir, "pack-a", _blob_items([packed]))
    _write_loose(git_dir, "blob", packed)
    loose_oid = _write_loose(git_dir, "blob", loose_only)

    oids = list(Repository.open(tmp_path).iter_all_oids())

    assert sorted(oids) == sorted({oid_of("blob", packed), loose_oid})
    assert len(oids) == len(set(oids))


def test_refs_are_read_through_the_repository(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    tree = _write_loose(git_dir, "tree", b"")
    commit = _write_loose(git_dir, "commit", _commit_body(tree))
    (git_dir / "refs" / "heads" / "main").write_text(f"{commit}\n", encoding="ascii")

    refs = Repository.open(tmp_path).refs()

    assert refs.head == commit
    assert refs.refs == {"refs/heads/main": commit}


def test_cache_never_exceeds_its_budget(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    bodies = [bytes([index]) * 100 for index in range(30)]
    _install_pack(git_dir, "pack-a", _blob_items(bodies))
    repo = Repository.open(tmp_path, limits=Limits(cache_bytes=1000))

    for body in bodies:
        assert repo.read(oid_of("blob", body)).body == body
        assert repo.cached_bytes <= 1000
    assert repo.cached_bytes > 0


def test_object_larger_than_cache_is_not_cached(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    big = b"z" * 2000
    oid = _write_loose(git_dir, "blob", big)
    repo = Repository.open(tmp_path, limits=Limits(cache_bytes=1000))

    assert repo.read(oid).body == big
    assert repo.cached_bytes == 0


def test_cache_evicts_least_recently_used_object(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    first = _write_loose(git_dir, "blob", b"a" * 100)
    second = _write_loose(git_dir, "blob", b"b" * 100)
    third = _write_loose(git_dir, "blob", b"c" * 100)
    # Each entry costs 100 + 128 bytes, so the budget holds two of them.
    repo = Repository.open(tmp_path, limits=Limits(cache_bytes=500))

    repo.read(first)
    repo.read(second)
    repo.read(first)
    repo.read(third)

    assert repo.cached_bytes == 2 * (100 + 128)
    assert repo.read(first).body == b"a" * 100


@PROPERTY
@given(
    budget=st.integers(min_value=0, max_value=3000),
    reads=st.lists(st.integers(min_value=0, max_value=9), min_size=1, max_size=40),
)
def test_cache_budget_holds_for_any_read_sequence(budget: int, reads: list[int]) -> None:
    bodies = [bytes([index]) * (50 + 40 * index) for index in range(10)]
    with TemporaryDirectory() as directory:
        git_dir = _make_git_dir(Path(directory))
        oids = [_write_loose(git_dir, "blob", body) for body in bodies]
        repo = Repository.open(Path(directory), limits=Limits(cache_bytes=budget))

        for index in reads:
            assert repo.read(oids[index]).body == bodies[index]
            assert repo.cached_bytes <= budget


def test_pack_index_symlinked_outside_the_git_dir_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    outside = tmp_path / "outside.idx"
    outside.write_bytes(b"not read")
    (git_dir / "objects" / "pack" / "pack-a.idx").symlink_to(outside)

    with pytest.raises(GitFormatError, match="outside the git directory"):
        Repository.open(tmp_path).read("0" * 40)


def test_pack_symlinked_outside_the_git_dir_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    pack_dir = git_dir / "objects" / "pack"
    (pack_dir / "pack-a.idx").write_bytes(b"not read")
    outside = tmp_path / "outside.pack"
    outside.write_bytes(b"not read")
    (pack_dir / "pack-a.pack").symlink_to(outside)

    with pytest.raises(GitFormatError, match="outside the git directory"):
        Repository.open(tmp_path).read("0" * 40)


def test_loose_object_symlinked_outside_the_git_dir_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"loose\n")
    path = git_dir / "objects" / oid[:2] / oid[2:]
    outside = tmp_path / "outside"
    path.rename(outside)
    path.symlink_to(outside)

    with pytest.raises(GitFormatError, match="outside the git directory"):
        Repository.open(tmp_path).read(oid)


def test_loose_object_symlinked_inside_the_git_dir_is_followed(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"loose\n")
    path = git_dir / "objects" / oid[:2] / oid[2:]
    inside = git_dir / "objects" / "elsewhere"
    path.rename(inside)
    path.symlink_to(inside)

    assert Repository.open(tmp_path).read(oid).body == b"loose\n"


def test_pack_index_larger_than_its_cap_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    monkeypatch.setattr(repo_module, "_MAX_INDEX_BYTES", 8)

    with pytest.raises(GitFormatError, match="larger than 8 bytes"):
        Repository.open(tmp_path).read(oid_of("blob", b"a\n"))


def test_unlistable_object_store_is_a_format_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    _write_loose(git_dir, "blob", b"a\n")
    repo = Repository.open(tmp_path)
    objects = git_dir / "objects"
    original_scandir = os.scandir

    def refuse(path: Path) -> object:
        if path == objects:
            raise PermissionError("denied")
        return original_scandir(path)

    monkeypatch.setattr(repo_module.os, "scandir", refuse)

    with pytest.raises(GitFormatError, match="cannot list objects"):
        list(repo.iter_all_oids())


def test_uninspectable_object_store_is_a_format_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    repo = Repository.open(tmp_path)
    original_is_dir = Path.is_dir

    def refuse(self: Path) -> bool:
        if self == git_dir / "objects":
            raise PermissionError("denied")
        return original_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", refuse)

    with pytest.raises(GitFormatError, match="cannot inspect objects"):
        list(repo.iter_all_oids())


def test_uninspectable_repository_path_is_a_format_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_git_dir(tmp_path)

    def refuse(_self: Path) -> NoReturn:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "is_dir", refuse)

    with pytest.raises(GitFormatError, match="cannot inspect the repository path"):
        Repository.open(tmp_path)


def test_git_dir_that_cannot_be_resolved_is_a_format_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"loose\n")
    original_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self == git_dir:
            raise RuntimeError("symlink loop")
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)

    with pytest.raises(GitFormatError, match="cannot resolve"):
        Repository.open(tmp_path).read(oid)


def test_fifo_in_place_of_a_pack_is_rejected_without_blocking(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    pack = write_pack([FullObject("blob", b"fifo\n")])
    pack_dir = git_dir / "objects" / "pack"
    (pack_dir / "pack-f.idx").write_bytes(index_for(pack, [oid_of("blob", b"fifo\n")]))
    os.mkfifo(pack_dir / "pack-f.pack")
    repo = Repository.open(tmp_path)

    error = raised_without_blocking(lambda: repo.read(oid_of("blob", b"fifo\n")))

    assert isinstance(error, GitFormatError)
    assert "not a regular file" in str(error)


@pytest.mark.parametrize(
    ("cap", "expected"),
    [pytest.param(2, None, id="cap-too-small"), pytest.param(3, True, id="cap-fits")],
)
def test_loose_walk_is_bounded_by_the_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: int, expected: bool | None
) -> None:
    # The store holds ``objects/pack`` and one fan-out directory with one object: three entries.
    git_dir = _make_git_dir(tmp_path)
    oid = _write_loose(git_dir, "blob", b"a\n")
    monkeypatch.setattr(repo_module, "_MAX_LOOSE_ENTRIES", cap)
    repo = Repository.open(tmp_path)

    if expected is None:
        with pytest.raises(GitFormatError, match="holds more than 0 entries"):
            list(repo.iter_all_oids())
    else:
        assert list(repo.iter_all_oids()) == [oid]


def test_unreadable_pack_index_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    (git_dir / "objects" / "pack" / "pack-bad.idx").write_bytes(b"not an index")

    with pytest.raises(GitFormatError):
        Repository.open(tmp_path).read("0" * 40)


class _IndexEntry:
    """A ``os.DirEntry`` stand-in for an ``.idx`` file."""

    def __init__(self, name: str) -> None:
        self.name = name

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return True


class _EndlessPackListing:
    """A pack directory listing that never ends, failing if read well past its cap."""

    def __init__(self, max_packs: int) -> None:
        self._max_packs = max_packs
        self.reads = 0

    def __enter__(self) -> "_EndlessPackListing":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def __iter__(self) -> "_EndlessPackListing":
        return self

    def __next__(self) -> _IndexEntry:
        self.reads += 1
        if self.reads > self._max_packs + 2:
            raise AssertionError("pack listing was read past the pack cap")
        return _IndexEntry(f"pack-{self.reads}.idx")


def test_pack_listing_stops_at_the_pack_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_git_dir(tmp_path)
    listing = _EndlessPackListing(max_packs=3)
    monkeypatch.setattr(repo_module.os, "scandir", lambda path: listing)
    repo = Repository.open(tmp_path, limits=Limits(max_packs=3))

    with pytest.raises(GitFormatError, match="more than 3 packs"):
        repo.read("0" * 40)
    assert listing.reads == 4


def test_companion_files_do_not_count_towards_the_pack_cap(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    for name in ("pack-a.rev", "pack-b.rev", "pack-b.keep", "pack-c.bitmap"):
        (git_dir / "objects" / "pack" / name).write_bytes(b"")
    repo = Repository.open(tmp_path, limits=Limits(max_packs=2))

    assert repo.read(oid_of("blob", b"a\n")).body == b"a\n"


def test_pack_directory_symlinked_outside_the_git_dir_is_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    pack_dir = git_dir / "objects" / "pack"
    pack_dir.rmdir()
    outside = tmp_path / "outside-packs"
    outside.mkdir()
    pack_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(GitFormatError, match="outside the git directory"):
        Repository.open(tmp_path).read("0" * 40)


def _index_bytes(git_dir: Path) -> int:
    """Return the total size of the ``.idx`` files under ``git_dir``."""
    return sum(path.stat().st_size for path in (git_dir / "objects" / "pack").glob("*.idx"))


def test_index_files_within_total_byte_budget_are_read(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    limits = Limits(max_total_index_bytes=_index_bytes(git_dir))
    repo = Repository.open(tmp_path, limits=limits)

    assert repo.read(oid_of("blob", b"b\n")).body == b"b\n"


def test_index_files_exceeding_total_byte_budget_are_rejected(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))
    limits = Limits(max_total_index_bytes=_index_bytes(git_dir) - 1)
    repo = Repository.open(tmp_path, limits=limits)

    with pytest.raises(GitFormatError, match="index files exceed .* bytes in total"):
        repo.read(oid_of("blob", b"a\n"))


def test_index_budget_is_checked_before_any_pack_is_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    _install_pack(git_dir, "pack-a", _blob_items([b"a\n"]))
    _install_pack(git_dir, "pack-b", _blob_items([b"b\n"]))

    def forbid(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("a pack was opened before the index budget was checked")

    monkeypatch.setattr(Pack, "open", forbid)
    limits = Limits(max_total_index_bytes=_index_bytes(git_dir) - 1)

    with pytest.raises(GitFormatError, match="index files exceed"):
        Repository.open(tmp_path, limits=limits).read(oid_of("blob", b"a\n"))


def test_index_path_that_became_a_fifo_is_rejected_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = _make_git_dir(tmp_path)
    fifo = git_dir / "objects" / "pack" / "pack-f.idx"
    os.mkfifo(fifo)
    monkeypatch.setattr(repo_module, "_list_pack_indexes", lambda _dir, _max: [fifo])
    repo = Repository.open(tmp_path)

    error = raised_without_blocking(lambda: repo.read("0" * 40))

    assert isinstance(error, GitFormatError)
    assert "pack-f.idx is not a regular file" in str(error)


def test_fifo_named_like_an_index_is_skipped_without_blocking(tmp_path: Path) -> None:
    git_dir = _make_git_dir(tmp_path)
    os.mkfifo(git_dir / "objects" / "pack" / "pack-f.idx")
    repo = Repository.open(tmp_path)

    error = raised_without_blocking(lambda: repo.read("0" * 40))

    assert isinstance(error, ObjectNotFound)
