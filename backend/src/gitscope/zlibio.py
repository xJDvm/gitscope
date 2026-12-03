"""Bounded zlib decompression for loose objects and packfile entries."""

import zlib

from gitscope.errors import GitFormatError


def inflate(data: bytes, *, expected: int | None, max_size: int) -> tuple[bytes, int]:
    """Decompress the zlib stream that starts at the beginning of ``data``.

    Decompression stops as soon as ``max_size + 1`` bytes have been produced, so
    a hostile stream cannot make this function allocate much more than
    ``max_size`` bytes.

    Args:
        data: Buffer whose prefix is a zlib stream. Bytes after the end of the
            stream are not decompressed and are reported as unconsumed.
        expected: Required decompressed size, or ``None`` to accept any size
            up to ``max_size``.
        max_size: Largest decompressed size accepted, in bytes.

    Returns:
        A ``(output, consumed)`` pair, where ``consumed`` is the number of
        leading bytes of ``data`` that make up the zlib stream.

    Raises:
        ValueError: If ``max_size`` is negative.
        GitFormatError: If the stream is corrupt or truncated, if its output
            exceeds ``max_size``, or if its size differs from ``expected``.
    """
    if max_size < 0:
        raise ValueError("max_size must be non-negative")
    decompressor = zlib.decompressobj()
    try:
        # zlib treats max_length=0 as "unlimited", so the +1 also keeps the cap finite.
        output = decompressor.decompress(data, max_size + 1)
    except zlib.error as exc:
        raise GitFormatError(f"corrupt zlib stream: {exc}") from exc
    if len(output) > max_size:
        raise GitFormatError(f"inflated size exceeds {max_size} bytes")
    if not decompressor.eof:
        raise GitFormatError("truncated zlib stream")
    if expected is not None and len(output) != expected:
        raise GitFormatError(f"inflated size {len(output)} differs from expected {expected}")
    consumed = len(data) - len(decompressor.unused_data)
    return output, consumed
