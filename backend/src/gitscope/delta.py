"""Git delta streams: size varints and copy/insert instructions."""

from typing import Final

from gitscope.errors import GitFormatError

_MAX_VARINT_BYTES: Final = 10
_COPY_FLAG: Final = 0x80
_DEFAULT_COPY_SIZE: Final = 0x10000


def read_varint(data: bytes, pos: int) -> tuple[int, int]:
    """Decode a little-endian base-128 varint, as used for delta sizes.

    Args:
        data: Buffer holding the varint.
        pos: Offset of the first varint byte within ``data``.

    Returns:
        A ``(value, next_pos)`` pair, where ``next_pos`` is the offset just past
        the varint.

    Raises:
        GitFormatError: If the varint is truncated or longer than
            ``_MAX_VARINT_BYTES`` bytes.
    """
    value = 0
    for count in range(_MAX_VARINT_BYTES):
        index = pos + count
        if index >= len(data):
            raise GitFormatError("truncated delta varint", offset=index)
        byte = data[index]
        value |= (byte & 0x7F) << (7 * count)
        if not byte & 0x80:
            return value, index + 1
    raise GitFormatError("delta varint is too long", offset=pos)


def apply_delta(base: bytes, delta: bytes, *, max_size: int) -> bytes:
    """Reconstruct a target object by applying a git delta to its base.

    The delta starts with the base size and the result size, both as varints.
    It is then a sequence of instructions: a copy (high bit set; bits 0-3 select
    offset bytes, bits 4-6 select size bytes, and a zero size means 0x10000) or
    an insert of 1-127 literal bytes. Opcode ``0x00`` is reserved and rejected.

    Args:
        base: Contents of the base object.
        delta: Delta stream, untrusted.
        max_size: Largest result size accepted, in bytes.

    Returns:
        The reconstructed target bytes.

    Raises:
        ValueError: If ``max_size`` is negative.
        GitFormatError: If the declared base size differs from ``len(base)``,
            the declared result size exceeds ``max_size``, a copy reads outside
            ``base``, the output grows past or ends short of the declared size,
            or the instruction stream is truncated or malformed.
    """
    if max_size < 0:
        raise ValueError("max_size must be non-negative")
    declared_base, pos = read_varint(delta, 0)
    if declared_base != len(base):
        raise GitFormatError(f"delta base size {declared_base} differs from {len(base)}")
    result_size, pos = read_varint(delta, pos)
    if result_size > max_size:
        raise GitFormatError(f"delta result size {result_size} exceeds {max_size} bytes")

    out = bytearray()
    while pos < len(delta):
        opcode = delta[pos]
        pos += 1
        if opcode & _COPY_FLAG:
            offset, size, pos = _read_copy_range(delta, pos, opcode)
            if offset + size > len(base):
                raise GitFormatError("delta copy reads past the end of the base", offset=pos)
            if len(out) + size > result_size:
                raise GitFormatError("delta output is longer than declared")
            out += base[offset : offset + size]
        elif opcode:
            end = pos + opcode
            if end > len(delta):
                raise GitFormatError("truncated delta insert", offset=pos)
            if len(out) + opcode > result_size:
                raise GitFormatError("delta output is longer than declared")
            out += delta[pos:end]
            pos = end
        else:
            raise GitFormatError("delta opcode 0x00 is reserved", offset=pos - 1)

    if len(out) != result_size:
        raise GitFormatError(f"delta produced {len(out)} bytes, declared {result_size}")
    return bytes(out)


def _read_copy_range(delta: bytes, pos: int, opcode: int) -> tuple[int, int, int]:
    """Decode the offset and size operands of a copy instruction.

    Returns:
        ``(offset, size, next_pos)``.
    """
    offset = 0
    size = 0
    for bit in range(4):
        if opcode & (1 << bit):
            offset |= _take_byte(delta, pos) << (8 * bit)
            pos += 1
    for bit in range(3):
        if opcode & (0x10 << bit):
            size |= _take_byte(delta, pos) << (8 * bit)
            pos += 1
    if size == 0:
        size = _DEFAULT_COPY_SIZE
    return offset, size, pos


def _take_byte(delta: bytes, pos: int) -> int:
    """Return ``delta[pos]``, raising :class:`GitFormatError` past the end."""
    if pos >= len(delta):
        raise GitFormatError("truncated delta copy operands", offset=pos)
    return delta[pos]
