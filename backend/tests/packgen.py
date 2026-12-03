"""Test-only writers for synthetic pack index files.

The writers do not validate their input, so tests can also build corrupt files
by patching the output and resealing it with :func:`seal`.
"""

import hashlib
import itertools
import struct
from collections.abc import Sequence
from typing import Final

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
