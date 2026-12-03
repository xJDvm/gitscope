"""Packfile reader: entry headers, ``OFS_DELTA``/``REF_DELTA`` and delta resolution.

A pack is a 12-byte header (``PACK``, version, object count), a sequence of
entries, and a 20-byte SHA-1 trailer over everything before it. Each entry
starts with a type and a little-endian size varint. A full object is followed
by a zlib stream of its body. An ``OFS_DELTA`` carries a backwards distance to
its base in the same pack; a ``REF_DELTA`` carries the object id of its base,
which may live in another pack or be loose.
"""

import hashlib
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final

from gitscope.delta import apply_delta
from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.fsio import NotRegularFileError, open_regular
from gitscope.idx import PackIndex
from gitscope.limits import Limits
from gitscope.objects import ObjectKind, Oid, RawObject, oid_of
from gitscope.zlibio import inflate

_PACK_MAGIC: Final = b"PACK"
_SUPPORTED_VERSIONS: Final = frozenset({2, 3})
_HEADER_SIZE: Final = 12
_TRAILER_SIZE: Final = 20
_RAW_OID_LEN: Final = 20
_MAX_VARINT_BYTES: Final = 10
# Type-and-size varint, then the offset varint or the 20-byte base name.
_MAX_ENTRY_HEADER: Final = 2 * _MAX_VARINT_BYTES + _RAW_OID_LEN
_CHUNK_SIZE: Final = 1024 * 1024
_FULL_KINDS: Final[dict[int, ObjectKind]] = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
_OFS_DELTA: Final = 6
_REF_DELTA: Final = 7
# A valid delta spends at least two bytes per copy (opcode and size byte) and one
# extra byte per 127 literal bytes, so a delta for an object of at most N bytes is
# at most 2N plus the two size varints. The slack keeps the bound explicit.
_DELTA_OVERHEAD: Final = 32


@dataclass(frozen=True, slots=True)
class _Full:
    """An entry that stores a complete object body.

    Attributes:
        kind: Object type named by the entry.
        body: Inflated object body.
    """

    kind: ObjectKind
    body: bytes


@dataclass(frozen=True, slots=True)
class _Delta:
    """An entry that stores a delta against another object.

    Attributes:
        base: Absolute pack offset of the base (``OFS_DELTA``) or the object id
            of the base (``REF_DELTA``).
        payload: Inflated delta stream.
    """

    base: int | Oid
    payload: bytes


class DeltaBudget:
    """Bytes of inflated delta payloads that may be alive during one top-level read.

    A read opens one budget and shares it with every pack and every cross-pack
    base it resolves on the way. A payload is charged before it is inflated and
    released once its delta has been applied, so the payloads alive at any moment
    of the read never total more than the budget, however many packs the chain
    crosses.

    The budget is mutable and is not thread-safe.
    """

    def __init__(self, limits: Limits) -> None:
        """Create a budget of :func:`_delta_size_limit` bytes for ``limits``.

        Args:
            limits: Caps that size the budget.
        """
        self._remaining = _delta_size_limit(limits)

    @property
    def remaining(self) -> int:
        """Bytes of the budget not charged to a live payload."""
        return self._remaining

    def charge(self, size: int, offset: int) -> None:
        """Reserve ``size`` bytes for a payload that is about to be inflated.

        Args:
            size: Declared size of the inflated payload.
            offset: Offset of the entry, for error reporting.

        Raises:
            GitFormatError: If ``size`` exceeds the bytes left in the budget.
        """
        if size > self._remaining:
            raise GitFormatError(
                f"delta size {size} exceeds {self._remaining} bytes left in the delta budget "
                "of its read",
                offset=offset,
            )
        self._remaining -= size

    def release(self, size: int) -> None:
        """Return ``size`` bytes charged by :meth:`charge` once the payload is dropped."""
        self._remaining += size


RefResolver = Callable[[Oid, DeltaBudget], RawObject]
"""Returns a fully resolved object for an id that the pack being read does not hold.

The resolver receives the delta budget of the read it serves and must pass it
on, so that every payload alive during one top-level read is charged to the same
budget. It is responsible for resolving the object itself, including any delta
chain it may have, and for its own cycle and depth guards.
"""


class Pack:
    """A verified packfile that can be read by offset or by object id.

    Instances are created with :meth:`open`. Entries are read from the file on
    demand, so memory use is bounded by the object size limits rather than by
    the pack size.

    An instance keeps mutable state while a read is in progress, so it is not
    thread-safe; use one instance per thread or serialise calls externally.
    """

    def __init__(
        self,
        path: Path,
        idx: PackIndex,
        limits: Limits,
        resolve_ref: RefResolver,
        end: int,
    ) -> None:
        """Bind a verified pack file to its index.

        Use :meth:`open` instead; it performs every check this constructor
        relies on.

        Args:
            path: Location of the ``.pack`` file.
            idx: Index that lists the objects of the pack.
            limits: Caps applied while reading entries.
            resolve_ref: Resolver for ``REF_DELTA`` bases stored elsewhere.
            end: Offset of the trailer, which is also the end of the entries.
        """
        self._path = path
        self._idx = idx
        self._limits = limits
        self._resolve_ref = resolve_ref
        self._end = end
        # Offsets whose entries are being resolved. Re-entry through a resolver
        # into an offset already on the stack is a cycle. This set is mutated
        # without locking, so concurrent reads on one instance are unsafe.
        self._in_flight: set[int] = set()

    @classmethod
    def open(
        cls,
        pack_path: Path,
        idx: PackIndex,
        limits: Limits,
        resolve_ref: RefResolver,
    ) -> "Pack":
        """Open and verify a packfile against its index.

        The whole file is hashed once, so a corrupt or substituted pack is
        rejected before any entry is read (invariant P2). Hashing reads every
        byte of the pack, so the cost of opening is proportional to the pack
        size, which is capped by ``limits.max_pack_bytes``. The repository caps
        the summed size of its packs by ``limits.max_total_pack_bytes`` before
        any of them is opened.

        The file is opened with ``O_NONBLOCK`` and its type is checked on the
        same descriptor. The size is then read from that handle with a seek to
        the end, and the hash covers exactly that many bytes. A file that grows
        after the size is read is not hashed beyond it, so a pack that is
        appended to after the check is not detected here. Per-object hashes in
        :meth:`read` still reject any entry that does not match its id.

        Args:
            pack_path: Location of the ``.pack`` file.
            idx: Index previously parsed from the matching ``.idx`` file.
            limits: Caps applied while reading entries.
            resolve_ref: Resolver for ``REF_DELTA`` bases stored outside this
                pack; it receives the base id and the delta budget and returns
                the resolved object.

        Returns:
            The pack, ready for :meth:`read` and :meth:`read_at`.

        Raises:
            GitFormatError: If the file cannot be read, is larger than
                ``limits.max_pack_bytes``, is truncated, is not a
                version 2 or 3 pack, declares an object count different from the
                index, has a trailer that does not match its contents, or has a
                trailer that differs from the pack checksum recorded in the index.
        """
        try:
            with open_regular(pack_path) as handle:
                handle.seek(0, 2)
                size = handle.tell()
                if size > limits.max_pack_bytes:
                    raise GitFormatError(f"pack is larger than {limits.max_pack_bytes} bytes")
                if size < _HEADER_SIZE + _TRAILER_SIZE:
                    raise GitFormatError("pack is truncated")
                handle.seek(0)
                magic, version, count = struct.unpack(">4sII", handle.read(_HEADER_SIZE))
                if magic != _PACK_MAGIC or version not in _SUPPORTED_VERSIONS:
                    raise GitFormatError("not a version 2 or 3 pack")
                if count != len(idx):
                    raise GitFormatError(
                        f"pack holds {count} objects but the index lists {len(idx)}"
                    )

                digest = hashlib.sha1(usedforsecurity=False)
                handle.seek(0)
                remaining = size - _TRAILER_SIZE
                while remaining:
                    chunk = handle.read(min(_CHUNK_SIZE, remaining))
                    if not chunk:
                        raise GitFormatError("pack changed while it was being verified")
                    digest.update(chunk)
                    remaining -= len(chunk)
                trailer = handle.read(_TRAILER_SIZE)
        except NotRegularFileError as exc:
            raise GitFormatError(f"{pack_path.name} is not a regular file") from exc
        except OSError as exc:
            raise GitFormatError(f"cannot read {pack_path.name}") from exc

        if trailer != digest.digest():
            raise GitFormatError("pack checksum does not match its contents")
        if trailer != idx.pack_checksum:
            raise GitFormatError("pack checksum does not match the index")
        return cls(pack_path, idx, limits, resolve_ref, end=size - _TRAILER_SIZE)

    def read(self, oid: Oid, *, budget: DeltaBudget | None = None) -> RawObject:
        """Read an object by id and verify its content.

        Args:
            oid: Object id as 40 lowercase hexadecimal digits.
            budget: Delta budget of the enclosing read. A new budget is created
                when omitted.

        Returns:
            The object, whose body hashes to ``oid``.

        Raises:
            ObjectNotFound: If the index does not list ``oid``.
            GitFormatError: If the entry or its delta chain is malformed, or the
                resolved content does not hash to ``oid``.
        """
        offset = self._idx.lookup(oid)
        if offset is None:
            raise ObjectNotFound(f"object {oid} is not in this pack", oid=oid)
        kind, body = self.read_at(offset, budget=budget)
        if oid_of(kind, body) != oid:
            raise GitFormatError(f"object content does not hash to {oid}", oid=oid, offset=offset)
        return RawObject(oid=oid, kind=kind, body=body)

    def read_at(
        self, offset: int, *, budget: DeltaBudget | None = None
    ) -> tuple[ObjectKind, bytes]:
        """Read and fully resolve the entry that starts at ``offset``.

        Delta chains are walked iteratively, collecting deltas until a full
        object or an external base is reached, and then applied in reverse
        order. Chains of more than ``max_delta_depth`` deltas and chains that
        revisit an offset are rejected (invariant P1). Every inflated delta is
        charged to ``budget`` while it is alive, including the deltas of the
        outer entries while an external base is being resolved.

        This method does not check the path of the pack: :meth:`Pack.open` does,
        once, before any entry is read. A file swapped after ``open`` is not
        detected here, but :meth:`read` hashes every object it returns against
        its id, so a substituted entry is rejected there (the time-of-check to
        time-of-use window is covered by that hash).

        Args:
            offset: Byte offset of an entry within the pack.
            budget: Delta budget of the enclosing read. A new budget is created
                when omitted.

        Returns:
            The object type and its body.

        Raises:
            GitFormatError: If the offset is outside the entry area, an entry
                header or payload is malformed or truncated, its type is not
                supported, its size exceeds the limits, the delta payloads alive
                in the read exceed the budget, a delta chain is cyclic or too
                long, the pack cannot be read, or a delta does not apply.
            ObjectNotFound: If a ``REF_DELTA`` base is missing from the pack and
                the resolver cannot find it.
        """
        if budget is None:
            budget = DeltaBudget(self._limits)
        claimed: list[int] = []
        deltas: list[bytes] = []
        try:
            with open_regular(self._path) as handle:
                kind, body = self._walk_chain(handle, offset, claimed, deltas, budget)
            for payload in reversed(deltas):
                body = apply_delta(body, payload, max_size=self._limits.max_object_size)
        except OSError as exc:
            raise GitFormatError("cannot read pack entry", offset=offset) from exc
        finally:
            self._in_flight.difference_update(claimed)
            budget.release(sum(len(payload) for payload in deltas))
        return kind, body

    def _walk_chain(
        self,
        handle: BinaryIO,
        offset: int,
        claimed: list[int],
        deltas: list[bytes],
        budget: DeltaBudget,
    ) -> tuple[ObjectKind, bytes]:
        """Follow delta bases until a full object or an external base is found.

        Args:
            handle: Open pack file.
            offset: Offset of the first entry of the chain.
            claimed: Receives every offset marked as in flight, so the caller
                can release them.
            deltas: Receives the inflated delta streams from the outermost entry
                to the innermost one. Each one is charged to ``budget``, and the
                caller releases the charge.
            budget: Delta budget of the enclosing read.

        Returns:
            ``(kind, body)`` of the full object or of the resolved external base.
        """
        current = offset
        while True:
            if current in self._in_flight:
                raise GitFormatError("delta chain contains a cycle", offset=current)
            self._in_flight.add(current)
            claimed.append(current)
            entry = self._read_entry(handle, current, budget)
            if isinstance(entry, _Full):
                return entry.kind, entry.body
            deltas.append(entry.payload)
            if len(deltas) > self._limits.max_delta_depth:
                raise GitFormatError(
                    f"delta chain is longer than {self._limits.max_delta_depth} deltas",
                    offset=offset,
                )
            if isinstance(entry.base, int):
                current = entry.base
                continue
            local = self._idx.lookup(entry.base)
            if local is None:
                resolved = self._resolve_ref(entry.base, budget)
                return resolved.kind, resolved.body
            current = local

    def _read_entry(self, handle: BinaryIO, offset: int, budget: DeltaBudget) -> _Full | _Delta:
        """Decode the header of one entry and inflate its payload.

        A delta is charged to ``budget`` before it is inflated, and the charge
        is released again if inflation fails. The caller owns the charge of a
        returned delta.

        Args:
            handle: Open pack file.
            offset: Offset of the entry.
            budget: Delta budget of the enclosing read. A delta whose declared
                size exceeds the bytes left in the budget is rejected before it
                is inflated.
        """
        if not _HEADER_SIZE <= offset < self._end:
            raise GitFormatError("pack offset lies outside the entry area", offset=offset)
        handle.seek(offset)
        raw = handle.read(min(_MAX_ENTRY_HEADER, self._end - offset))
        type_code, size, pos = _parse_type_and_size(raw, offset)

        if type_code in _FULL_KINDS:
            if size > self._limits.max_object_size:
                raise GitFormatError(f"object size {size} exceeds max_object_size", offset=offset)
            payload = self._inflate_payload(handle, offset + pos, size)
            return _Full(kind=_FULL_KINDS[type_code], body=payload)

        if type_code == _OFS_DELTA:
            distance, pos = _parse_ofs_distance(raw, pos, offset)
            if distance == 0 or distance > offset - _HEADER_SIZE:
                raise GitFormatError("OFS_DELTA base lies outside the pack", offset=offset)
            base: int | Oid = offset - distance
        elif type_code == _REF_DELTA:
            if pos + _RAW_OID_LEN > len(raw):
                raise GitFormatError("REF_DELTA base name is truncated", offset=offset)
            base = raw[pos : pos + _RAW_OID_LEN].hex()
            pos += _RAW_OID_LEN
        else:
            raise GitFormatError(f"unsupported pack entry type {type_code}", offset=offset)

        budget.charge(size, offset)
        try:
            payload = self._inflate_payload(handle, offset + pos, size)
        except BaseException:
            budget.release(size)
            raise
        return _Delta(base=base, payload=payload)

    def _inflate_payload(self, handle: BinaryIO, start: int, size: int) -> bytes:
        """Inflate the zlib stream that starts at ``start`` and must yield ``size`` bytes."""
        available = self._end - start
        if available <= 0:
            raise GitFormatError("pack entry is truncated", offset=start)
        handle.seek(start)
        window = handle.read(min(_compressed_bound(size), available))
        payload, _ = inflate(window, expected=size, max_size=size)
        return payload


def _parse_type_and_size(raw: bytes, offset: int) -> tuple[int, int, int]:
    """Decode the type and size of an entry.

    The first byte holds the type in bits 4-6 and the low four size bits; each
    following byte with the high bit set adds seven more size bits.

    Returns:
        ``(type_code, size, next_pos)``, where ``next_pos`` indexes ``raw``.
    """
    if not raw:
        raise GitFormatError("pack entry is truncated", offset=offset)
    first = raw[0]
    type_code = (first >> 4) & 0x7
    size = first & 0x0F
    byte = first
    shift = 4
    pos = 1
    while byte & 0x80:
        if pos >= _MAX_VARINT_BYTES or pos >= len(raw):
            raise GitFormatError("pack entry header is truncated or too long", offset=offset)
        byte = raw[pos]
        size |= (byte & 0x7F) << shift
        shift += 7
        pos += 1
    return type_code, size, pos


def _parse_ofs_distance(raw: bytes, pos: int, offset: int) -> tuple[int, int]:
    """Decode the backwards distance of an ``OFS_DELTA`` entry.

    Git's offset encoding adds one before shifting on every continuation byte,
    so every multi-byte encoding has a unique value.

    Returns:
        ``(distance, next_pos)``.
    """
    if pos >= len(raw):
        raise GitFormatError("OFS_DELTA distance is truncated", offset=offset)
    byte = raw[pos]
    distance = byte & 0x7F
    pos += 1
    while byte & 0x80:
        if pos >= _MAX_VARINT_BYTES or pos >= len(raw):
            raise GitFormatError("OFS_DELTA distance is truncated or too long", offset=offset)
        byte = raw[pos]
        distance = ((distance + 1) << 7) | (byte & 0x7F)
        pos += 1
    return distance, pos


def _delta_size_limit(limits: Limits) -> int:
    """Return the largest total of delta streams alive in one read under ``limits``."""
    return 2 * limits.max_object_size + _DELTA_OVERHEAD


def _compressed_bound(raw_size: int) -> int:
    """Return an upper bound on the zlib stream length for ``raw_size`` input bytes.

    zlib stores incompressible data in blocks of at most 64 KiB, each with a
    5-byte header, plus 6 bytes of stream framing.
    """
    return raw_size + 5 * (raw_size // 16384 + 1) + 16
