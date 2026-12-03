"""Test-only encoder that produces valid git deltas for property tests."""

from typing import Final

BLOCK: Final = 16
"""Length of the aligned base blocks indexed for copy matches."""
_MAX_INSERT: Final = 127
_MAX_COPY: Final = 0x10000


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as a little-endian base-128 varint.

    Args:
        value: Integer to encode; must be non-negative.

    Returns:
        The encoded bytes, at least one byte long.
    """
    if value < 0:
        raise ValueError("varints encode non-negative integers only")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def make_delta(base: bytes, target: bytes) -> bytes:
    """Build a delta that turns ``base`` into ``target``.

    The encoder indexes aligned 16-byte blocks of ``base``. It walks ``target``
    greedily: at each position it copies the longest run that continues a
    matching block (up to 0x10000 bytes), and otherwise emits literal bytes in
    inserts of at most 127 bytes.

    Args:
        base: Source object contents.
        target: Contents the delta must reproduce.

    Returns:
        A delta stream accepted by ``gitscope.delta.apply_delta``.
    """
    index: dict[bytes, int] = {}
    for offset in range(0, len(base) - BLOCK + 1, BLOCK):
        index.setdefault(base[offset : offset + BLOCK], offset)

    out = bytearray(encode_varint(len(base)))
    out += encode_varint(len(target))
    literal = bytearray()
    pos = 0
    while pos < len(target):
        match = index.get(target[pos : pos + BLOCK]) if pos + BLOCK <= len(target) else None
        if match is None:
            literal.append(target[pos])
            pos += 1
            if len(literal) == _MAX_INSERT:
                _flush_insert(out, literal)
            continue
        length = BLOCK
        while (
            match + length < len(base)
            and pos + length < len(target)
            and length < _MAX_COPY
            and base[match + length] == target[pos + length]
        ):
            length += 1
        _flush_insert(out, literal)
        _emit_copy(out, match, length)
        pos += length
    _flush_insert(out, literal)
    return bytes(out)


def _flush_insert(out: bytearray, literal: bytearray) -> None:
    """Append pending literal bytes as insert instructions and clear them."""
    if literal:
        out.append(len(literal))
        out += literal
        literal.clear()


def _emit_copy(out: bytearray, offset: int, size: int) -> None:
    """Append a copy instruction, writing only the non-zero offset and size bytes."""
    opcode = 0x80
    operands = bytearray()
    for bit in range(4):
        byte = (offset >> (8 * bit)) & 0xFF
        if byte:
            opcode |= 1 << bit
            operands.append(byte)
    for bit in range(3):
        byte = (size >> (8 * bit)) & 0xFF
        if byte:
            opcode |= 0x10 << bit
            operands.append(byte)
    out.append(opcode)
    out += operands
