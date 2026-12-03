"""Test-only writers for synthetic pack index files.

The writers do not validate their input, so tests can also build corrupt files
by patching the output and resealing it with :func:`seal`.
"""

import hashlib
import itertools
import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from gitscope.objects import ObjectKind, Oid

LARGE_FLAG: Final = 0x8000_0000
"""Set in a 32-bit offset slot to mark an index into the 64-bit offset table."""
RAW_OID_LEN: Final = 20
"""Length of a raw object name."""


def seal(body: bytes) -> bytes:
    """Append the SHA-1 of ``body``, which is the trailer every index ends with.

    Args:
        body: Index contents without the final checksum.

    Returns:
        ``body`` followed by its 20-byte SHA-1.
    """
    return body + hashlib.sha1(body, usedforsecurity=False).digest()


def _fanout_bytes(sorted_names: Sequence[bytes]) -> bytes:
    """Encode the cumulative 256-entry fanout table for names already sorted."""
    buckets = [0] * 256
    for name in sorted_names:
        buckets[name[0]] += 1
    return struct.pack(">256I", *itertools.accumulate(buckets))


def build_idx(
    entries: Sequence[tuple[bytes, int]], *, pack_checksum: bytes = bytes(RAW_OID_LEN)
) -> bytes:
    """Write a version 2 index for ``(raw oid, pack offset)`` pairs.

    Offsets of 2**31 and above go to the 64-bit table in ascending oid order,
    as git writes them. CRC values are zero.

    Args:
        entries: Raw 20-byte object names with their pack offsets.
        pack_checksum: The 20 bytes recorded in the trailer as the pack checksum.

    Returns:
        The complete index file, with a valid trailer.
    """
    ordered = sorted(entries, key=lambda entry: entry[0])
    out = bytearray(b"\xfftOc" + struct.pack(">I", 2))
    out += _fanout_bytes([name for name, _ in ordered])
    for name, _ in ordered:
        out += name
    out += b"\0\0\0\0" * len(ordered)
    large: list[int] = []
    for _, offset in ordered:
        if offset >= LARGE_FLAG:
            out += struct.pack(">I", LARGE_FLAG | len(large))
            large.append(offset)
        else:
            out += struct.pack(">I", offset)
    for offset in large:
        out += struct.pack(">Q", offset)
    out += pack_checksum
    return seal(bytes(out))


def build_idx_v1(
    entries: Sequence[tuple[bytes, int]], *, pack_checksum: bytes = bytes(RAW_OID_LEN)
) -> bytes:
    """Write a version 1 index, which has no magic and interleaves offsets and names.

    Args:
        entries: Raw 20-byte object names with their 32-bit pack offsets.
        pack_checksum: The 20 bytes recorded in the trailer as the pack checksum.

    Returns:
        The complete version 1 index file.
    """
    ordered = sorted(entries, key=lambda entry: entry[0])
    out = bytearray(_fanout_bytes([name for name, _ in ordered]))
    for name, offset in ordered:
        out += struct.pack(">I", offset) + name
    out += pack_checksum
    return seal(bytes(out))


_TYPE_CODES: Final[dict[ObjectKind, int]] = {"commit": 1, "tree": 2, "blob": 3, "tag": 4}
_OFS_DELTA: Final = 6
_REF_DELTA: Final = 7


@dataclass(frozen=True, slots=True)
class FullObject:
    """A complete object to store in a synthetic pack.

    Attributes:
        kind: Object type.
        body: Object content without the header.
    """

    kind: ObjectKind
    body: bytes


@dataclass(frozen=True, slots=True)
class OfsDelta:
    """A delta against an earlier item of the same pack, encoded by distance.

    Attributes:
        base: Index of the base item within the pack's item list.
        delta: Delta stream, for example from ``deltagen.make_delta``.
    """

    base: int
    delta: bytes


@dataclass(frozen=True, slots=True)
class RefDelta:
    """A delta against an object named by id, which may be stored elsewhere.

    Attributes:
        base: Object id of the base.
        delta: Delta stream.
    """

    base: Oid
    delta: bytes


@dataclass(frozen=True, slots=True)
class RawEntry:
    """An entry written verbatim, for building malformed packs.

    Attributes:
        type_code: Three-bit entry type written into the header.
        payload: Bytes that follow the header and prefix, zlib-compressed.
        prefix: Bytes between the header and the zlib stream, such as an
            ``OFS_DELTA`` distance.
    """

    type_code: int
    payload: bytes
    prefix: bytes = b""


PackItem = FullObject | OfsDelta | RefDelta | RawEntry


@dataclass(frozen=True, slots=True)
class SyntheticPack:
    """A pack file written by :func:`write_pack`.

    Attributes:
        data: Complete pack contents, including the trailer.
        offsets: Byte offset of each item within ``data``.
    """

    data: bytes
    offsets: tuple[int, ...]

    @property
    def checksum(self) -> bytes:
        """The 20-byte trailer of the pack."""
        return self.data[-20:]


def encode_entry_header(type_code: int, size: int) -> bytes:
    """Encode an entry's type and size: 4 low size bits, then 7 bits per byte.

    Args:
        type_code: Three-bit entry type.
        size: Size of the payload, which is the uncompressed length.

    Returns:
        The header bytes.
    """
    byte = (type_code << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(byte | 0x80)
        byte = size & 0x7F
        size >>= 7
    out.append(byte)
    return bytes(out)


def encode_ofs_distance(distance: int) -> bytes:
    """Encode a positive distance with git's offset encoding.

    Each continuation byte is written after subtracting one from the value, so
    every distance has exactly one encoding.

    Args:
        distance: Non-negative distance from the entry to its base.

    Returns:
        The encoded bytes.
    """
    out = bytearray([distance & 0x7F])
    distance >>= 7
    while distance:
        distance -= 1
        out.append(0x80 | (distance & 0x7F))
        distance >>= 7
    out.reverse()
    return bytes(out)


def _encode_entry(type_code: int, payload: bytes, prefix: bytes = b"") -> bytes:
    """Encode one entry: header, prefix, then the zlib-compressed payload."""
    return encode_entry_header(type_code, len(payload)) + prefix + zlib.compress(payload)


def write_pack(
    items: Sequence[PackItem], *, version: int = 2, count: int | None = None
) -> SyntheticPack:
    """Write a pack with a valid SHA-1 trailer.

    Args:
        items: Entries in pack order. An :class:`OfsDelta` must refer to an
            earlier item.
        version: Pack version written into the header.
        count: Object count written into the header; defaults to ``len(items)``.

    Returns:
        The pack bytes and the offset of every item.

    Raises:
        ValueError: If an :class:`OfsDelta` refers to an item that is not
            earlier in the list.
    """
    out = bytearray(b"PACK" + struct.pack(">II", version, len(items) if count is None else count))
    offsets: list[int] = []
    for index, item in enumerate(items):
        offset = len(out)
        offsets.append(offset)
        if isinstance(item, FullObject):
            out += _encode_entry(_TYPE_CODES[item.kind], item.body)
        elif isinstance(item, OfsDelta):
            if not 0 <= item.base < index:
                raise ValueError("an OFS_DELTA must refer to an earlier item")
            distance = offset - offsets[item.base]
            out += _encode_entry(_OFS_DELTA, item.delta, encode_ofs_distance(distance))
        elif isinstance(item, RefDelta):
            out += _encode_entry(_REF_DELTA, item.delta, bytes.fromhex(item.base))
        else:
            out += _encode_entry(item.type_code, item.payload, item.prefix)
    trailer = hashlib.sha1(bytes(out), usedforsecurity=False).digest()
    return SyntheticPack(data=bytes(out) + trailer, offsets=tuple(offsets))


def index_for(pack: SyntheticPack, oids: Sequence[Oid]) -> bytes:
    """Write the index that lists ``oids`` at the offsets of ``pack``.

    Args:
        pack: Pack whose items the index describes.
        oids: Object id of each item, in the same order as ``pack.offsets``.

    Returns:
        A version 2 index whose trailer records ``pack.checksum``.
    """
    entries = [(bytes.fromhex(oid), offset) for oid, offset in zip(oids, pack.offsets, strict=True)]
    return build_idx(entries, pack_checksum=pack.checksum)
