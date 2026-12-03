import tracemalloc
import zlib

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.errors import GitFormatError
from gitscope.limits import MIB
from gitscope.zlibio import inflate


def test_round_trip_returns_payload_and_full_consumed_length() -> None:
    payload = b"blob 5\x00hello" * 100
    compressed = zlib.compress(payload)

    output, consumed = inflate(compressed, expected=len(payload), max_size=MIB)

    assert output == payload
    assert consumed == len(compressed)


def test_consumed_excludes_trailing_garbage() -> None:
    compressed = zlib.compress(b"tree 0\x00")
    garbage = b"\x78\x9c not a stream \xff\x00"

    output, consumed = inflate(compressed + garbage, expected=None, max_size=MIB)

    assert output == b"tree 0\x00"
    assert consumed == len(compressed)


def test_empty_payload_round_trips() -> None:
    compressed = zlib.compress(b"")

    assert inflate(compressed, expected=0, max_size=0) == (b"", len(compressed))


def test_payload_of_exactly_max_size_is_accepted() -> None:
    payload = b"x" * 1000
    compressed = zlib.compress(payload)

    output, _ = inflate(compressed, expected=None, max_size=1000)

    assert output == payload


def test_payload_one_byte_over_max_size_is_rejected() -> None:
    compressed = zlib.compress(b"x" * 1001)

    with pytest.raises(GitFormatError):
        inflate(compressed, expected=None, max_size=1000)


@pytest.mark.parametrize("cut", [1, 2, 6])
def test_truncated_stream_raises(cut: int) -> None:
    compressed = zlib.compress(b"commit 200\x00" + b"parent " * 20)

    with pytest.raises(GitFormatError, match="truncated|corrupt"):
        inflate(compressed[:-cut], expected=None, max_size=MIB)


def test_empty_input_is_truncated() -> None:
    with pytest.raises(GitFormatError, match="truncated"):
        inflate(b"", expected=None, max_size=MIB)


def test_zlib_bomb_is_stopped_near_max_size() -> None:
    bomb = zlib.compress(bytes(10 * MIB))
    tracemalloc.start()
    try:
        with pytest.raises(GitFormatError, match="exceeds"):
            inflate(bomb, expected=None, max_size=MIB)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # CPython briefly holds the capped output block and its final bytes copy, so the
    # peak is about 2 * max_size plus zlib state. It must stay far below the 10 MiB
    # the bomb would expand to.
    assert peak < 3 * MIB


@pytest.mark.parametrize("expected", [0, 999, 1001, 10 * MIB])
def test_size_differing_from_expected_raises(expected: int) -> None:
    compressed = zlib.compress(b"y" * 1000)

    with pytest.raises(GitFormatError, match="expected"):
        inflate(compressed, expected=expected, max_size=MIB)


def test_negative_max_size_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="max_size"):
        inflate(zlib.compress(b""), expected=None, max_size=-1)


def test_corrupt_header_raises_format_error() -> None:
    with pytest.raises(GitFormatError, match="corrupt"):
        inflate(b"\x00\x01 definitely not zlib", expected=None, max_size=MIB)


@settings(max_examples=100, deadline=None)
@given(
    data=st.binary(max_size=4096),
    max_size=st.integers(min_value=0, max_value=8192),
)
def test_arbitrary_bytes_only_succeed_or_raise_format_error(data: bytes, max_size: int) -> None:
    try:
        output, consumed = inflate(data, expected=None, max_size=max_size)
    except GitFormatError:
        return
    assert len(output) <= max_size
    assert 0 < consumed <= len(data)


@settings(max_examples=100, deadline=None)
@given(
    payload=st.binary(max_size=2048),
    flips=st.lists(
        st.tuples(st.integers(min_value=0), st.integers(min_value=0, max_value=255)),
        max_size=8,
    ),
    cut=st.integers(min_value=0),
)
def test_mutated_valid_streams_only_succeed_or_raise_format_error(
    payload: bytes, flips: list[tuple[int, int]], cut: int
) -> None:
    buffer = bytearray(zlib.compress(payload))
    for position, value in flips:
        buffer[position % len(buffer)] = value
    mutated = bytes(buffer[: cut % (len(buffer) + 1)])

    try:
        output, consumed = inflate(mutated, expected=len(payload), max_size=4096)
    except GitFormatError:
        return
    assert output == payload
    assert consumed <= len(mutated)
