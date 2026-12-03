"""Object ids, loose object reading, and commit, tree and tag parsing.

Text policy. Names that identify an object or a person (tree entry names, tag
names, signature names and emails) are decoded as UTF-8 with
``errors="surrogateescape"``. Distinct byte names therefore stay distinct
strings, and ``name.encode("utf-8", "surrogateescape")`` restores the original
bytes exactly. Such strings may contain lone surrogates (U+DC80 to U+DCFF), so
a presentation layer must encode them with ``surrogateescape``; strict UTF-8
encoding raises ``UnicodeEncodeError``. Commit and tag messages are display
text and keep ``errors="replace"``, as do diagnostics in error messages, which
must stay encodable.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.fsio import NotRegularFileError, read_regular
from gitscope.limits import Limits
from gitscope.zlibio import inflate

Oid = str
"""Object id: 40 lowercase hexadecimal digits."""

ObjectKind = Literal["commit", "tree", "blob", "tag"]
"""The four git object types."""

_KINDS: Final[dict[str, ObjectKind]] = {
    "commit": "commit",
    "tree": "tree",
    "blob": "blob",
    "tag": "tag",
}
_OID_RE: Final = re.compile(r"[0-9a-f]{40}")
_OID_BYTES_RE: Final = re.compile(rb"[0-9a-f]{40}")
_SIZE_RE: Final = re.compile(rb"0|[1-9][0-9]{0,19}")
_SIGNATURE_RE: Final = re.compile(
    r"(?P<name>.*?) ?<(?P<email>[^<>]*)> (?P<timestamp>0|[1-9][0-9]{0,18}) (?P<tz>[+-][0-9]{4})"
)
_TREE_MODES: Final = frozenset({b"100644", b"100755", b"120000", b"40000", b"160000"})
_RAW_OID_LEN: Final = 20
# Longest legal header is "commit " + 20 digits + NUL; the slack keeps the bound explicit.
_MAX_HEADER_LEN: Final = 64
_DEFAULT_LIMITS: Final = Limits()


@dataclass(frozen=True, slots=True)
class RawObject:
    """A loose object whose content has been verified against its id.

    Attributes:
        oid: Object id the content was verified against.
        kind: Object type named in the header.
        body: Object content without the header.
    """

    oid: Oid
    kind: ObjectKind
    body: bytes


@dataclass(frozen=True, slots=True)
class Signature:
    """A person and time stamp from an ``author``, ``committer`` or ``tagger`` line.

    Attributes:
        name: Display name, decoded as described in the module notes; may be empty.
        email: Email address between the angle brackets, decoded like ``name``.
        timestamp: Seconds since the Unix epoch.
        tz: Offset from UTC as written in the object, such as ``+0100`` or ``-0430``.
    """

    name: str
    email: str
    timestamp: int
    tz: str


@dataclass(frozen=True, slots=True)
class Commit:
    """A parsed commit object.

    Attributes:
        oid: Id of the commit object.
        tree: Id of the root tree.
        parents: Parent commit ids in header order; empty for a root commit.
        author: Author signature.
        committer: Committer signature.
        message: Message after the blank line, decoded as UTF-8 with replacement.
            Not an identifier, so lossy decoding is acceptable here.
    """

    oid: Oid
    tree: Oid
    parents: tuple[Oid, ...]
    author: Signature
    committer: Signature
    message: str


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One entry of a tree object.

    Attributes:
        mode: Octal mode as written in the tree, such as ``100644`` or ``40000``.
        name: Single path component, decoded with ``surrogateescape`` as described in
            the module notes; it may contain lone surrogates.
        oid: Id of the blob, subtree or submodule commit.
    """

    mode: str
    name: str
    oid: Oid


@dataclass(frozen=True, slots=True)
class Tag:
    """A parsed annotated tag object.

    Attributes:
        object: Id of the tagged object.
        type: Type of the tagged object.
        tag: Tag name, decoded like :attr:`TreeEntry.name`.
        tagger: Tagger signature, or ``None`` when the tag has no tagger line.
        message: Message after the blank line, decoded as UTF-8 with replacement.
    """

    object: Oid
    type: ObjectKind
    tag: str
    tagger: Signature | None
    message: str


def is_oid(value: str) -> bool:
    """Return whether ``value`` is a well-formed object id.

    Args:
        value: Candidate string.

    Returns:
        ``True`` for exactly 40 lowercase hexadecimal digits.
    """
    return _OID_RE.fullmatch(value) is not None


def oid_of(kind: ObjectKind, body: bytes) -> Oid:
    """Compute the object id that git assigns to an object.

    The id is the SHA-1 of ``"<kind> <len>\\0"`` followed by the body. SHA-1 is
    required by the git object format; it is not used for security here.

    Args:
        kind: Object type.
        body: Object content without the header.

    Returns:
        The 40-character lowercase hexadecimal object id.
    """
    header = f"{kind} {len(body)}\0".encode("ascii")
    return hashlib.sha1(header + body, usedforsecurity=False).hexdigest()


def read_loose(path: Path, oid: Oid, limits: Limits) -> RawObject:
    """Read and verify a loose object file.

    The file is inflated with a bounded decompressor, its header is checked,
    and its content is hashed and compared with ``oid`` (invariant O1).

    Args:
        path: Path of the loose object file, ``objects/xx/yyyy...``.
        oid: Object id the file is expected to hold.
        limits: Caps applied to the object size.

    Returns:
        The verified object.

    Raises:
        GitFormatError: If ``oid`` is malformed, the file is unreadable, is not a
            regular file, or is too large, the zlib stream is corrupt, trailing
            bytes follow it, the header is malformed, the declared size differs
            from the content, the content exceeds ``limits.max_object_size``, or
            the content does not hash to ``oid``.
        ObjectNotFound: If no file exists at ``path``.
    """
    if not is_oid(oid):
        raise GitFormatError(f"not an object id: {oid!r}")
    raw_cap = limits.max_object_size + _MAX_HEADER_LEN
    compressed_cap = _compressed_bound(raw_cap)
    compressed = _read_regular(path, oid, compressed_cap)
    if len(compressed) > compressed_cap:
        raise GitFormatError("loose object is larger than the size limit", oid=oid)

    raw, consumed = inflate(compressed, expected=None, max_size=raw_cap)
    if consumed != len(compressed):
        raise GitFormatError("trailing data after loose object stream", oid=oid)
    nul = raw.find(b"\0", 0, _MAX_HEADER_LEN + 1)
    if nul < 0:
        raise GitFormatError("loose object header is missing", oid=oid)
    kind_name, space, size_text = raw[:nul].partition(b" ")
    kind = _KINDS.get(kind_name.decode("ascii", errors="replace"))
    if not space or kind is None or _SIZE_RE.fullmatch(size_text) is None:
        raise GitFormatError("malformed loose object header", oid=oid)

    body = raw[nul + 1 :]
    declared = int(size_text.decode("ascii"))
    if declared != len(body):
        raise GitFormatError(
            f"declared size {declared} differs from actual size {len(body)}", oid=oid
        )
    if len(body) > limits.max_object_size:
        raise GitFormatError("object exceeds max_object_size", oid=oid)
    if oid_of(kind, body) != oid:
        raise GitFormatError(f"object content does not hash to {oid}", oid=oid)
    return RawObject(oid=oid, kind=kind, body=body)


def parse_commit(body: bytes) -> Commit:
    """Parse the content of a commit object.

    Unknown headers, including ``gpgsig`` and ``mergetag`` with their
    continuation lines, are skipped.

    Args:
        body: Commit content without the header.

    Returns:
        The parsed commit; its ``oid`` is computed from ``body``.

    Raises:
        GitFormatError: If a required header is missing or duplicated, an id or
            signature is malformed, or the headers are otherwise invalid.
    """
    pairs, message = _split_headers(body)
    tree = _single(pairs, b"tree")
    author = _single(pairs, b"author")
    committer = _single(pairs, b"committer")
    if tree is None or author is None or committer is None:
        raise GitFormatError("commit is missing its tree, author or committer")
    parents = tuple(_parse_oid(value) for key, value in pairs if key == b"parent")
    return Commit(
        oid=oid_of("commit", body),
        tree=_parse_oid(tree),
        parents=parents,
        author=_parse_signature(author),
        committer=_parse_signature(committer),
        message=message.decode("utf-8", errors="replace"),
    )


def parse_tree(body: bytes, *, limits: Limits = _DEFAULT_LIMITS) -> list[TreeEntry]:
    """Parse the content of a tree object.

    Each entry is ``<mode> <name>NUL<20 raw oid bytes>``. Names must be a
    single non-empty path component other than ``.`` and ``..``.

    Args:
        body: Tree content without the header.
        limits: Caps applied to the number of entries.

    Returns:
        The entries in the order they appear in the tree.

    Raises:
        GitFormatError: If an entry is truncated, has an unknown mode or an
            invalid name, or the tree exceeds ``limits.max_tree_entries``.
    """
    entries: list[TreeEntry] = []
    pos = 0
    while pos < len(body):
        space = body.find(b" ", pos)
        if space < 0:
            raise GitFormatError("tree entry is missing its mode separator")
        nul = body.find(b"\0", space + 1)
        if nul < 0:
            raise GitFormatError("tree entry is missing its name terminator")
        end = nul + 1 + _RAW_OID_LEN
        if end > len(body):
            raise GitFormatError("tree entry is truncated")
        mode = body[pos:space]
        name = body[space + 1 : nul]
        if mode not in _TREE_MODES:
            raise GitFormatError(f"unknown tree entry mode {mode.decode('ascii', 'replace')!r}")
        if name in (b"", b".", b"..") or b"/" in name:
            raise GitFormatError(f"invalid tree entry name {name.decode('utf-8', 'replace')!r}")
        entries.append(
            TreeEntry(
                mode=mode.decode("ascii"),
                name=name.decode("utf-8", errors="surrogateescape"),
                oid=body[nul + 1 : end].hex(),
            )
        )
        if len(entries) > limits.max_tree_entries:
            raise GitFormatError(f"tree exceeds {limits.max_tree_entries} entries")
        pos = end
    return entries


def parse_tag(body: bytes) -> Tag:
    """Parse the content of an annotated tag object.

    Args:
        body: Tag content without the header.

    Returns:
        The parsed tag.

    Raises:
        GitFormatError: If ``object``, ``type`` or ``tag`` is missing or
            duplicated, the type is not a git object type, or an id or
            signature is malformed.
    """
    pairs, message = _split_headers(body)
    object_id = _single(pairs, b"object")
    type_name = _single(pairs, b"type")
    name = _single(pairs, b"tag")
    tagger = _single(pairs, b"tagger")
    if object_id is None or type_name is None or name is None:
        raise GitFormatError("tag is missing its object, type or tag header")
    kind = _KINDS.get(type_name.decode("ascii", errors="replace"))
    if kind is None:
        raise GitFormatError("tag names an unknown object type")
    return Tag(
        object=_parse_oid(object_id),
        type=kind,
        tag=name.decode("utf-8", errors="surrogateescape"),
        tagger=None if tagger is None else _parse_signature(tagger),
        message=message.decode("utf-8", errors="replace"),
    )


def _read_regular(path: Path, oid: Oid, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes of a regular loose object file.

    Raises:
        ObjectNotFound: If no file exists at ``path``.
        GitFormatError: If the file cannot be read or is not a regular file.
    """
    try:
        return read_regular(path, limit)
    except FileNotFoundError as exc:
        raise ObjectNotFound(f"object {oid} not found", oid=oid) from exc
    except NotRegularFileError as exc:
        raise GitFormatError(f"object {oid} is not a regular file", oid=oid) from exc
    except OSError as exc:
        raise GitFormatError(f"cannot read object {oid}", oid=oid) from exc


def _compressed_bound(raw_size: int) -> int:
    """Return an upper bound on the zlib output for ``raw_size`` input bytes.

    zlib never expands data by more than one 5-byte stored-block header per
    64 KiB plus the 6 bytes of stream framing.
    """
    return raw_size + 5 * (raw_size // 16384 + 1) + 16


def _split_headers(body: bytes) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """Split a commit or tag body into ``(key, value)`` headers and a message.

    Continuation lines (starting with a space) belong to the preceding header
    and are dropped.
    """
    head, _, message = body.partition(b"\n\n")
    pairs: list[tuple[bytes, bytes]] = []
    for line in head.split(b"\n"):
        if not line or line.startswith(b" "):
            continue
        key, _, value = line.partition(b" ")
        pairs.append((key, value))
    return pairs, message


def _single(pairs: list[tuple[bytes, bytes]], key: bytes) -> bytes | None:
    """Return the value of a header that may occur at most once."""
    values = [value for name, value in pairs if name == key]
    if len(values) > 1:
        raise GitFormatError(f"duplicate {key.decode('ascii')} header")
    return values[0] if values else None


def _parse_oid(raw: bytes) -> Oid:
    """Validate a hexadecimal object id taken from a header."""
    if _OID_BYTES_RE.fullmatch(raw) is None:
        raise GitFormatError("malformed object id in header")
    return raw.decode("ascii")


def _parse_signature(raw: bytes) -> Signature:
    """Parse ``Name <email> <timestamp> <tz>``."""
    match = _SIGNATURE_RE.fullmatch(raw.decode("utf-8", errors="surrogateescape"))
    if match is None:
        raise GitFormatError("malformed signature line")
    return Signature(
        name=match.group("name"),
        email=match.group("email"),
        timestamp=int(match.group("timestamp")),
        tz=match.group("tz"),
    )
