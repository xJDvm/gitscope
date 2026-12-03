"""Reader for version 2 pack index files (``.idx``).

Layout, all integers big-endian: magic ``\\377tOc``, version ``2``, a 256-entry
fanout table, the sorted SHA-1 table, the CRC-32 table, the 32-bit offset table
(offsets of 2**31 and above are indices into a 64-bit table), the 64-bit offset
table, and a trailer holding the pack checksum and the SHA-1 of the index.
"""

import hashlib
import itertools
import struct
from collections.abc import Iterator
from typing import Final

from gitscope.errors import GitFormatError
from gitscope.objects import Oid, is_oid

_MAGIC: Final = b"\xfftOc"
_VERSION: Final = 2
_HEADER_SIZE: Final = 8
_FANOUT_ENTRIES: Final = 256
_FANOUT_SIZE: Final = 4 * _FANOUT_ENTRIES
_SHA_LEN: Final = 20
_TRAILER_SIZE: Final = 2 * _SHA_LEN
_LARGE_FLAG: Final = 0x8000_0000
# A pack starts with a 12-byte header, so no object can begin before this offset.
_MIN_OBJECT_OFFSET: Final = 12


def _read_uint(data: bytes, start: int, width: int) -> int:
    """Read a big-endian unsigned integer of 4 or 8 bytes at ``start``."""
    return int.from_bytes(data[start : start + width], "big")


class PackIndex:
    """A parsed version 2 pack index.

    Instances are created with :meth:`parse`. The index keeps the file bytes and
    decodes entries on demand, so it holds no per-object Python objects.
    """

    def __init__(self, data: bytes, fanout: tuple[int, ...]) -> None:
        """Bind a validated index buffer to its fanout table.

        Use :meth:`parse` instead; it performs every check this constructor
        relies on.

        Args:
            data: Complete index file contents.
            fanout: The 256 cumulative counts read from the file.
        """
        self._data = data
        self._fanout = fanout
        self._count = fanout[-1]
        self._names_start = _HEADER_SIZE + _FANOUT_SIZE
        self._offsets_start = self._names_start + (_SHA_LEN + 4) * self._count
        self._large_start = self._offsets_start + 4 * self._count
        self._large_count = (len(data) - _TRAILER_SIZE - self._large_start) // 8

    @classmethod
    def parse(cls, data: bytes) -> "PackIndex":
        """Parse and fully validate an index file.

        Every structural check runs here, so later lookups cannot fail on
        malformed structure.

        Args:
            data: Complete contents of a ``.idx`` file.

        Returns:
            The index.

        Raises:
            GitFormatError: If the file is truncated or oversized for its entry
                count, is not a version 2 index, has a fanout table that is not
                non-decreasing or disagrees with the SHA table, has a SHA table
                that is not strictly increasing, has a trailer that does not
                match the SHA-1 of the file, or has an offset that points inside
                the pack header or outside the 64-bit offset table.
        """
        if len(data) < _HEADER_SIZE + _FANOUT_SIZE + _TRAILER_SIZE:
            raise GitFormatError("pack index is truncated")
        if data[:4] != _MAGIC:
            raise GitFormatError("unsupported idx version or not a pack index")
        (version,) = struct.unpack_from(">I", data, 4)
        if version != _VERSION:
            raise GitFormatError(f"unsupported idx version {version}")
        fanout: tuple[int, ...] = struct.unpack_from(">256I", data, _HEADER_SIZE)
        if any(low > high for low, high in itertools.pairwise(fanout)):
            raise GitFormatError("pack index fanout is not non-decreasing")

        count = fanout[-1]
        fixed_size = _HEADER_SIZE + _FANOUT_SIZE + (_SHA_LEN + 8) * count + _TRAILER_SIZE
        large_size = len(data) - fixed_size
        if large_size < 0 or large_size % 8:
            raise GitFormatError("pack index size does not match its entry count")

        # A memoryview hashes the file without copying it.
        covered = memoryview(data)[:-_SHA_LEN]
        if hashlib.sha1(covered, usedforsecurity=False).digest() != data[-_SHA_LEN:]:
            raise GitFormatError("pack index checksum does not match its contents")

        index = cls(data, fanout)
        index._check_names()
        index._check_offsets()
        return index

    def __len__(self) -> int:
        """Return the number of objects listed in the index."""
        return self._count

    @property
    def pack_checksum(self) -> bytes:
        """The 20-byte SHA-1 that the index records for its pack file."""
        return self._data[-_TRAILER_SIZE:-_SHA_LEN]

    def lookup(self, oid: Oid) -> int | None:
        """Find the pack offset of an object.

        Args:
            oid: Object id as 40 lowercase hexadecimal digits.

        Returns:
            The byte offset of the object within the pack, or ``None`` if the
            index does not list it.

        Raises:
            GitFormatError: If ``oid`` is not a well-formed object id.
        """
        if not is_oid(oid):
            raise GitFormatError(f"not an object id: {oid!r}")
        target = bytes.fromhex(oid)
        first = target[0]
        low = self._fanout[first - 1] if first else 0
        high = self._fanout[first]
        while low < high:
            middle = (low + high) // 2
            name = self._name(middle)
            if name == target:
                return self._offset_at(middle)
            if name < target:
                low = middle + 1
            else:
                high = middle
        return None

    def offsets(self) -> Iterator[tuple[Oid, int]]:
        """Iterate over ``(oid, offset)`` pairs in ascending oid order."""
        for position in range(self._count):
            yield self._name(position).hex(), self._offset_at(position)

    def _name(self, position: int) -> bytes:
        """Return the raw 20-byte object name at ``position`` in the SHA table."""
        start = self._names_start + _SHA_LEN * position
        return self._data[start : start + _SHA_LEN]

    def _offset_at(self, position: int) -> int:
        """Decode the pack offset of the entry at ``position``."""
        raw = _read_uint(self._data, self._offsets_start + 4 * position, 4)
        if not raw & _LARGE_FLAG:
            return raw
        slot = raw & ~_LARGE_FLAG
        if slot >= self._large_count:
            raise GitFormatError("pack index large offset is out of range")
        return _read_uint(self._data, self._large_start + 8 * slot, 8)

    def _check_names(self) -> None:
        """Verify the SHA table is strictly increasing and matches the fanout."""
        buckets = [0] * _FANOUT_ENTRIES
        previous = b""
        for position in range(self._count):
            name = self._name(position)
            if position and name <= previous:
                raise GitFormatError("pack index SHA table is not strictly increasing")
            buckets[name[0]] += 1
            previous = name
        running = 0
        for first, bucket in enumerate(buckets):
            running += bucket
            if running != self._fanout[first]:
                raise GitFormatError("pack index fanout does not match the SHA table")

    def _check_offsets(self) -> None:
        """Verify every offset points past the pack header and into the large table."""
        for position in range(self._count):
            if self._offset_at(position) < _MIN_OBJECT_OFFSET:
                raise GitFormatError("pack index offset points inside the pack header")
