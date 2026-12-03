import os
import zlib
from pathlib import Path

import pytest
from blocking import raised_without_blocking
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.limits import Limits
from gitscope.objects import (
    Commit,
    ObjectKind,
    RawObject,
    Signature,
    Tag,
    TreeEntry,
    is_oid,
    oid_of,
    parse_commit,
    parse_tag,
    parse_tree,
    read_loose,
)

EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
HELLO_BLOB = "b6fc4c620b67d95f953a5c1c1230aaab5db5a1b0"
TREE_A = "1" * 40
TREE_B = "2" * 40
PARENT_A = "a" * 40
PARENT_B = "b" * 40
RAW_TREE = bytes.fromhex("3" * 40)

FUZZ = settings(
    max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


def _loose_path(root: Path, oid: str) -> Path:
    return root / "objects" / oid[:2] / oid[2:]


def _write_loose(root: Path, oid: str, raw: bytes) -> Path:
    """Store ``raw`` (header included) as a zlib-compressed loose object."""
    path = _loose_path(root, oid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(raw))
    return path


def _write_loose_object(root: Path, kind: ObjectKind, body: bytes) -> tuple[str, Path]:
    oid = oid_of(kind, body)
    path = _write_loose(root, oid, f"{kind} {len(body)}\0".encode() + body)
    return oid, path


def _sig(name: str = "Ana Ruiz", email: str = "ana@example.com", tz: str = "+0100") -> bytes:
    return f"{name} <{email}> 1700000000 {tz}".encode()


def _commit_body(*, parents: tuple[str, ...] = (), message: bytes = b"subject\n\nbody\n") -> bytes:
    lines = [f"tree {TREE_A}".encode()]
    lines += [f"parent {p}".encode() for p in parents]
    lines += [b"author " + _sig(), b"committer " + _sig(name="Bo", email="bo@example.com")]
    return b"\n".join(lines) + b"\n\n" + message


def _tree_body(*entries: tuple[bytes, bytes, bytes]) -> bytes:
    return b"".join(mode + b" " + name + b"\0" + raw for mode, name, raw in entries)


# --- object ids -----------------------------------------------------------------


def test_empty_blob_and_tree_ids_match_git() -> None:
    assert oid_of("blob", b"") == EMPTY_BLOB
    assert oid_of("tree", b"") == EMPTY_TREE


def test_hello_blob_id_matches_git() -> None:
    assert oid_of("blob", b"hello") == HELLO_BLOB


@pytest.mark.parametrize(
    "value",
    ["", "a" * 39, "a" * 41, "A" * 40, "g" * 40, "a" * 40 + "\n", " " + "a" * 39],
)
def test_is_oid_rejects_malformed_values(value: str) -> None:
    assert not is_oid(value)


def test_is_oid_accepts_lowercase_hex() -> None:
    assert is_oid(EMPTY_BLOB)


# --- loose objects --------------------------------------------------------------


def test_read_loose_returns_verified_object(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", b"hello\n")

    obj = read_loose(path, oid, Limits())

    assert obj == RawObject(oid=oid, kind="blob", body=b"hello\n")


def test_read_loose_accepts_empty_tree(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "tree", b"")

    assert read_loose(path, EMPTY_TREE, Limits()).body == b""


def test_read_loose_accepts_body_of_exactly_max_object_size(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", b"x" * 10)

    assert read_loose(path, oid, Limits(max_object_size=10)).body == b"x" * 10


def test_read_loose_missing_file_is_object_not_found(tmp_path: Path) -> None:
    with pytest.raises(ObjectNotFound):
        read_loose(_loose_path(tmp_path, EMPTY_BLOB), EMPTY_BLOB, Limits())


def test_read_loose_hash_mismatch_is_rejected(tmp_path: Path) -> None:
    _, path = _write_loose_object(tmp_path, "blob", b"hello")

    with pytest.raises(GitFormatError, match="does not hash"):
        read_loose(path, "f" * 40, Limits())


def test_read_loose_file_named_for_other_content_is_rejected(tmp_path: Path) -> None:
    path = _write_loose(tmp_path, EMPTY_BLOB, b"blob 5\0hello")

    with pytest.raises(GitFormatError, match="does not hash"):
        read_loose(path, EMPTY_BLOB, Limits())


def test_read_loose_declared_size_mismatch_is_rejected(tmp_path: Path) -> None:
    path = _write_loose(tmp_path, HELLO_BLOB, b"blob 7\0hello")

    with pytest.raises(GitFormatError, match="declared size 7"):
        read_loose(path, HELLO_BLOB, Limits())


def test_read_loose_declared_size_shorter_than_content_is_rejected(tmp_path: Path) -> None:
    path = _write_loose(tmp_path, HELLO_BLOB, b"blob 4\0hello")

    with pytest.raises(GitFormatError, match="declared size 4"):
        read_loose(path, HELLO_BLOB, Limits())


@pytest.mark.parametrize(
    "raw",
    [
        b"book 5\0hello",
        b"blob+5\0hello",
        b"blob +5\0hello",
        b"blob -5\0hello",
        b"blob 05\0hello",
        b"blob \0hello",
        b"blob\0hello",
        b"blob 99999999999999999999999\0hello",
    ],
)
def test_read_loose_malformed_header_is_rejected(tmp_path: Path, raw: bytes) -> None:
    path = _write_loose(tmp_path, HELLO_BLOB, raw)

    with pytest.raises(GitFormatError, match="header"):
        read_loose(path, HELLO_BLOB, Limits())


def test_read_loose_header_without_terminator_is_rejected(tmp_path: Path) -> None:
    path = _write_loose(tmp_path, HELLO_BLOB, b"blob 5 hello")

    with pytest.raises(GitFormatError, match="header"):
        read_loose(path, HELLO_BLOB, Limits())


def test_read_loose_overlong_header_is_rejected(tmp_path: Path) -> None:
    path = _write_loose(tmp_path, HELLO_BLOB, b"blob " + b"9" * 80 + b"\0hello")

    with pytest.raises(GitFormatError, match="header"):
        read_loose(path, HELLO_BLOB, Limits())


def test_read_loose_body_over_max_object_size_is_rejected(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", b"x" * 11)

    with pytest.raises(GitFormatError, match="max_object_size"):
        read_loose(path, oid, Limits(max_object_size=10))


def test_read_loose_compressed_file_over_bound_is_rejected(tmp_path: Path) -> None:
    path = _loose_path(tmp_path, EMPTY_BLOB)
    path.parent.mkdir(parents=True)
    path.write_bytes(os.urandom(4096))

    with pytest.raises(GitFormatError, match="larger than the size limit"):
        read_loose(path, EMPTY_BLOB, Limits(max_object_size=10))


def test_read_loose_trailing_bytes_after_stream_are_rejected(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", b"hello")
    path.write_bytes(path.read_bytes() + b"junk")

    with pytest.raises(GitFormatError, match="trailing"):
        read_loose(path, oid, Limits())


def test_read_loose_corrupt_stream_is_rejected(tmp_path: Path) -> None:
    path = _loose_path(tmp_path, EMPTY_BLOB)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not zlib at all")

    with pytest.raises(GitFormatError):
        read_loose(path, EMPTY_BLOB, Limits())


def test_read_loose_rejects_malformed_oid(tmp_path: Path) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", b"hello")

    with pytest.raises(GitFormatError, match="not an object id"):
        read_loose(path, oid.upper(), Limits())


def test_read_loose_directory_in_place_of_file_is_format_error(tmp_path: Path) -> None:
    _loose_path(tmp_path, EMPTY_BLOB).mkdir(parents=True)

    with pytest.raises(GitFormatError) as info:
        read_loose(_loose_path(tmp_path, EMPTY_BLOB), EMPTY_BLOB, Limits())

    assert not isinstance(info.value, ObjectNotFound)


def test_read_loose_fifo_in_place_of_file_is_rejected_without_blocking(tmp_path: Path) -> None:
    path = _loose_path(tmp_path, EMPTY_BLOB)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)

    error = raised_without_blocking(lambda: read_loose(path, EMPTY_BLOB, Limits()))

    assert isinstance(error, GitFormatError)
    assert not isinstance(error, ObjectNotFound)
    assert "not a regular file" in str(error)


@FUZZ
@given(body=st.binary(max_size=300), kind=st.sampled_from(["blob", "tree", "commit", "tag"]))
def test_read_loose_round_trips_any_body(tmp_path: Path, body: bytes, kind: ObjectKind) -> None:
    oid, path = _write_loose_object(tmp_path, kind, body)

    assert read_loose(path, oid, Limits()) == RawObject(oid=oid, kind=kind, body=body)


@FUZZ
@given(
    body=st.binary(min_size=1, max_size=300),
    position=st.integers(min_value=0, max_value=10_000),
    flip=st.integers(min_value=1, max_value=255),
)
def test_read_loose_bit_flips_give_format_error_or_correct_object(
    tmp_path: Path, body: bytes, position: int, flip: int
) -> None:
    oid, path = _write_loose_object(tmp_path, "blob", body)
    mutated = bytearray(path.read_bytes())
    mutated[position % len(mutated)] ^= flip
    path.write_bytes(bytes(mutated))

    try:
        obj = read_loose(path, oid, Limits())
    except GitFormatError:
        return
    assert obj.body == body


@FUZZ
@given(data=st.binary(max_size=400))
def test_read_loose_arbitrary_bytes_give_only_format_error(tmp_path: Path, data: bytes) -> None:
    path = _loose_path(tmp_path, EMPTY_BLOB)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)

    try:
        read_loose(path, EMPTY_BLOB, Limits())
    except GitFormatError:
        return
    pytest.fail("arbitrary bytes must not verify as the empty blob")


# --- commits --------------------------------------------------------------------


def test_parse_commit_reads_root_commit() -> None:
    body = _commit_body()

    commit = parse_commit(body)

    assert commit == Commit(
        oid=oid_of("commit", body),
        tree=TREE_A,
        parents=(),
        author=Signature(
            name="Ana Ruiz", email="ana@example.com", timestamp=1700000000, tz="+0100"
        ),
        committer=Signature(name="Bo", email="bo@example.com", timestamp=1700000000, tz="+0100"),
        message="subject\n\nbody\n",
    )


def test_parse_commit_keeps_two_parents_in_order() -> None:
    commit = parse_commit(_commit_body(parents=(PARENT_A, PARENT_B)))

    assert commit.parents == (PARENT_A, PARENT_B)


def test_parse_commit_skips_multiline_gpgsig() -> None:
    body = (
        f"tree {TREE_A}\nparent {PARENT_A}\n".encode()
        + b"author "
        + _sig()
        + b"\ncommitter "
        + _sig()
        + b"\ngpgsig -----BEGIN PGP SIGNATURE-----\n"
        + b" \n"
        + b" iQEzBAABCAAdFiEE\n"
        + b" -----END PGP SIGNATURE-----\n"
        + b"\nsigned message\n"
    )

    commit = parse_commit(body)

    assert commit.parents == (PARENT_A,)
    assert commit.message == "signed message\n"


def test_parse_commit_skips_mergetag_and_encoding_headers() -> None:
    body = (
        f"tree {TREE_A}\n".encode()
        + b"author "
        + _sig()
        + b"\ncommitter "
        + _sig()
        + b"\nencoding ISO-8859-1\nmergetag object "
        + PARENT_B.encode()
        + b"\n type commit\n tag v1\n \n tagged text\n"
        + b"\nmessage\n"
    )

    commit = parse_commit(body)

    assert commit.message == "message\n"
    assert commit.parents == ()


def test_parse_commit_reads_timezone_with_negative_offset() -> None:
    body = (
        f"tree {TREE_A}\n".encode()
        + b"author "
        + _sig(tz="-0430")
        + b"\ncommitter "
        + _sig(tz="-0430")
        + b"\n\nmsg"
    )

    commit = parse_commit(body)

    assert commit.author.tz == "-0430"
    assert commit.author.timestamp == 1700000000
    assert commit.committer.tz == "-0430"


def test_parse_commit_without_blank_line_has_empty_message() -> None:
    body = f"tree {TREE_A}\nauthor {_sig().decode()}\ncommitter {_sig().decode()}\n".encode()

    assert parse_commit(body).message == ""


def test_parse_commit_replaces_invalid_utf8_in_message() -> None:
    commit = parse_commit(_commit_body(message=b"bad \xff byte\n"))

    assert commit.message == "bad � byte\n"


def test_parse_commit_accepts_empty_name_and_zero_timestamp() -> None:
    body = (
        f"tree {TREE_A}\n".encode()
        + b"author <anon@example.com> 0 +0000\ncommitter "
        + _sig()
        + b"\n\n"
    )

    author = parse_commit(body).author

    assert author == Signature(name="", email="anon@example.com", timestamp=0, tz="+0000")


def test_parse_commit_keeps_non_utf8_signature_names_distinct() -> None:
    body = (
        f"tree {TREE_A}\n".encode()
        + b"author Ana\xff <ana@example.com> 1700000000 +0000\ncommitter "
        + _sig()
        + b"\n\nmessage\n"
    )

    author = parse_commit(body).author

    assert author.name == "Ana\udcff"
    assert author.name.encode("utf-8", "surrogateescape") == b"Ana\xff"


@pytest.mark.parametrize(
    "body",
    [
        b"author " + _sig() + b"\ncommitter " + _sig() + b"\n\nx",
        f"tree {TREE_A}\ncommitter ".encode() + _sig() + b"\n\nx",
        f"tree {TREE_A}\nauthor ".encode() + _sig() + b"\n\nx",
    ],
)
def test_parse_commit_missing_required_header_is_rejected(body: bytes) -> None:
    with pytest.raises(GitFormatError, match="missing"):
        parse_commit(body)


def test_parse_commit_duplicate_tree_is_rejected() -> None:
    body = _commit_body().replace(b"tree ", f"tree {TREE_B}\ntree ".encode(), 1)

    with pytest.raises(GitFormatError, match="duplicate tree"):
        parse_commit(body)


@pytest.mark.parametrize(
    "line",
    [
        b"tree XYZ",
        b"tree " + b"A" * 40,
        b"parent " + b"a" * 39,
        b"tree",
    ],
)
def test_parse_commit_malformed_oid_is_rejected(line: bytes) -> None:
    body = line + b"\n" + _commit_body()[len(f"tree {TREE_A}\n") :]

    with pytest.raises(GitFormatError):
        parse_commit(body)


@pytest.mark.parametrize(
    "signature",
    [
        b"Ana ana@example.com 1700000000 +0100",
        b"Ana <ana@example.com> 1700000000 0100",
        b"Ana <ana@example.com> 1700000000",
        b"Ana <ana@example.com> +5 +0100",
        b"Ana <ana@example.com> 1700000000 +0100 extra",
    ],
)
def test_parse_commit_malformed_signature_is_rejected(signature: bytes) -> None:
    body = f"tree {TREE_A}\n".encode() + b"author " + signature + b"\ncommitter " + _sig() + b"\n\n"

    with pytest.raises(GitFormatError, match="signature"):
        parse_commit(body)


@FUZZ
@given(body=st.binary(max_size=400))
def test_parse_commit_arbitrary_bytes_give_only_format_error(body: bytes) -> None:
    try:
        commit = parse_commit(body)
    except GitFormatError:
        return
    assert commit.oid == oid_of("commit", body)


# --- trees ----------------------------------------------------------------------


def test_parse_tree_reads_all_modes_in_order() -> None:
    body = _tree_body(
        (b"100644", b"README", RAW_TREE),
        (b"100755", b"run.sh", RAW_TREE),
        (b"120000", b"link", RAW_TREE),
        (b"40000", b"src", RAW_TREE),
        (b"160000", b"vendor", RAW_TREE),
    )

    entries = parse_tree(body)

    assert [e.mode for e in entries] == ["100644", "100755", "120000", "40000", "160000"]
    assert [e.name for e in entries] == ["README", "run.sh", "link", "src", "vendor"]
    assert all(e.oid == "3" * 40 for e in entries)


def test_parse_tree_of_empty_body_is_empty() -> None:
    assert parse_tree(b"") == []


def test_parse_tree_accepts_names_with_spaces_and_dots() -> None:
    body = _tree_body((b"100644", b"my file.txt", RAW_TREE), (b"100644", b"..hidden", RAW_TREE))

    assert [e.name for e in parse_tree(body)] == ["my file.txt", "..hidden"]


def test_parse_tree_keeps_distinct_non_utf8_names_distinct() -> None:
    body = _tree_body((b"100644", b"a\xff", RAW_TREE), (b"100644", b"a\xfe", RAW_TREE))

    assert [entry.name for entry in parse_tree(body)] == ["a\udcff", "a\udcfe"]


def test_parse_tree_keeps_valid_utf8_name_unchanged() -> None:
    body = _tree_body((b"100644", "café ñ.md".encode(), RAW_TREE))

    assert [entry.name for entry in parse_tree(body)] == ["café ñ.md"]


@pytest.mark.parametrize("name", [b"..", b".", b"", b"a/b", b"/", b"x/"])
def test_parse_tree_invalid_name_is_rejected(name: bytes) -> None:
    body = _tree_body((b"100644", name, RAW_TREE))

    with pytest.raises(GitFormatError, match="name"):
        parse_tree(body)


@pytest.mark.parametrize("mode", [b"100664", b"040000", b"644", b"120001", b""])
def test_parse_tree_unknown_mode_is_rejected(mode: bytes) -> None:
    body = _tree_body((mode, b"file", RAW_TREE))

    with pytest.raises(GitFormatError, match="mode"):
        parse_tree(body)


def test_parse_tree_truncated_oid_is_rejected() -> None:
    body = _tree_body((b"100644", b"file", RAW_TREE))[:-1]

    with pytest.raises(GitFormatError, match="truncated"):
        parse_tree(body)


def test_parse_tree_missing_name_terminator_is_rejected() -> None:
    with pytest.raises(GitFormatError):
        parse_tree(b"100644 file" + RAW_TREE)


def test_parse_tree_missing_mode_separator_is_rejected() -> None:
    with pytest.raises(GitFormatError, match="mode separator"):
        parse_tree(b"100644")


def test_parse_tree_enforces_max_tree_entries() -> None:
    body = _tree_body(*[(b"100644", f"f{i}".encode(), RAW_TREE) for i in range(3)])

    assert len(parse_tree(body, limits=Limits(max_tree_entries=3))) == 3
    with pytest.raises(GitFormatError, match="2 entries"):
        parse_tree(body, limits=Limits(max_tree_entries=2))


_NAMES = st.text(min_size=1, max_size=20).filter(
    lambda s: s not in (".", "..") and "/" not in s and "\0" not in s
)
_MODES = st.sampled_from(["100644", "100755", "120000", "40000", "160000"])


@FUZZ
@given(entries=st.lists(st.tuples(_MODES, _NAMES, st.binary(min_size=20, max_size=20))))
def test_parse_tree_round_trips_generated_entries(
    entries: list[tuple[str, str, bytes]],
) -> None:
    body = b"".join(
        mode.encode() + b" " + name.encode() + b"\0" + raw for mode, name, raw in entries
    )

    parsed = parse_tree(body)

    assert parsed == [TreeEntry(mode=mode, name=name, oid=raw.hex()) for mode, name, raw in entries]


_BYTE_NAMES = st.binary(min_size=1, max_size=20).filter(
    lambda name: b"/" not in name and b"\0" not in name and name not in (b".", b"..")
)


@FUZZ
@given(names=st.lists(_BYTE_NAMES, min_size=1, max_size=8, unique=True))
def test_parse_tree_names_are_distinct_and_restore_their_bytes(names: list[bytes]) -> None:
    body = _tree_body(*[(b"100644", name, RAW_TREE) for name in names])

    parsed = [entry.name for entry in parse_tree(body)]

    assert len(set(parsed)) == len(names)
    assert [name.encode("utf-8", "surrogateescape") for name in parsed] == names


@FUZZ
@given(body=st.binary(max_size=400))
def test_parse_tree_arbitrary_bytes_give_only_format_error(body: bytes) -> None:
    try:
        entries = parse_tree(body)
    except GitFormatError:
        return
    assert all("/" not in e.name and e.name not in (".", "..") for e in entries)


# --- tags -----------------------------------------------------------------------


def test_parse_tag_with_tagger() -> None:
    body = (
        f"object {PARENT_A}\ntype commit\ntag v1.0\n".encode()
        + b"tagger "
        + _sig(tz="-0430")
        + b"\n\nrelease notes\n"
    )

    tag = parse_tag(body)

    assert tag == Tag(
        object=PARENT_A,
        type="commit",
        tag="v1.0",
        tagger=Signature(
            name="Ana Ruiz", email="ana@example.com", timestamp=1700000000, tz="-0430"
        ),
        message="release notes\n",
    )


def test_parse_tag_without_tagger_and_with_signature() -> None:
    body = (
        f"object {TREE_A}\ntype tree\ntag old\n".encode()
        + b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n"
        + b"\nold tag\n"
    )

    tag = parse_tag(body)

    assert tag.tagger is None
    assert tag.type == "tree"
    assert tag.message == "old tag\n"


@pytest.mark.parametrize("kind", ["commit", "tree", "blob", "tag"])
def test_parse_tag_accepts_every_object_type(kind: str) -> None:
    body = f"object {PARENT_A}\ntype {kind}\ntag t\n\n".encode()

    assert parse_tag(body).type == kind


@pytest.mark.parametrize(
    "body",
    [
        b"type commit\ntag t\n\n",
        f"object {PARENT_A}\ntag t\n\n".encode(),
        f"object {PARENT_A}\ntype commit\n\n".encode(),
    ],
)
def test_parse_tag_missing_header_is_rejected(body: bytes) -> None:
    with pytest.raises(GitFormatError, match="missing"):
        parse_tag(body)


def test_parse_tag_unknown_type_is_rejected() -> None:
    with pytest.raises(GitFormatError, match="unknown object type"):
        parse_tag(f"object {PARENT_A}\ntype book\ntag t\n\n".encode())


def test_parse_tag_malformed_object_id_is_rejected() -> None:
    with pytest.raises(GitFormatError, match="object id"):
        parse_tag(b"object nothex\ntype commit\ntag t\n\n")


@FUZZ
@given(body=st.binary(max_size=400))
def test_parse_tag_arbitrary_bytes_give_only_format_error(body: bytes) -> None:
    try:
        parse_tag(body)
    except GitFormatError:
        return
