import pytest
from deltagen import encode_varint, make_delta
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.delta import apply_delta, read_varint
from gitscope.errors import GitFormatError

PROPERTY = settings(max_examples=100, deadline=None)


def _header(base_size: int, result_size: int) -> bytes:
    return encode_varint(base_size) + encode_varint(result_size)


@st.composite
def base_and_target(draw: st.DrawFn) -> tuple[bytes, bytes]:
    """Draw a base and a target that mixes random bytes with slices of the base."""
    base = draw(st.binary(max_size=2000))
    target = bytearray()
    for _ in range(draw(st.integers(0, 8))):
        if draw(st.booleans()):
            target += draw(st.binary(max_size=200))
        else:
            start = draw(st.integers(0, len(base)))
            stop = draw(st.integers(start, len(base)))
            target += base[start:stop]
    return base, bytes(target)


@given(st.integers(min_value=0, max_value=2**62))
@PROPERTY
def test_varint_round_trips(value: int) -> None:
    encoded = encode_varint(value)

    assert read_varint(encoded, 0) == (value, len(encoded))


def test_varint_reads_from_offset() -> None:
    data = b"\xff\xff" + encode_varint(300)

    assert read_varint(data, 2) == (300, len(data))


def test_varint_truncated_raises() -> None:
    with pytest.raises(GitFormatError, match="truncated"):
        read_varint(b"\x80\x80", 0)


def test_varint_past_end_raises() -> None:
    with pytest.raises(GitFormatError, match="truncated"):
        read_varint(b"", 0)


def test_varint_longer_than_ten_bytes_raises() -> None:
    with pytest.raises(GitFormatError, match="too long"):
        read_varint(b"\x80" * 11 + b"\x00", 0)


def test_varint_of_ten_bytes_is_accepted() -> None:
    encoded = b"\x80" * 9 + b"\x01"

    assert read_varint(encoded, 0) == (1 << 63, 10)


def test_insert_and_copy_reconstruct_target() -> None:
    base = b"hello world"
    delta = _header(len(base), 11) + bytes([0x05]) + b"HELLO" + bytes([0x91, 5, 6])

    assert apply_delta(base, delta, max_size=11) == b"HELLO world"


def test_copy_with_zero_size_means_0x10000() -> None:
    base = bytes(range(256)) * 256
    assert len(base) == 0x10000
    delta = _header(len(base), len(base)) + bytes([0x80])

    assert apply_delta(base, delta, max_size=len(base)) == base


def test_copy_with_explicit_size_0x10000_uses_three_size_bytes() -> None:
    base = b"x" * 0x10000
    delta = _header(len(base), len(base)) + bytes([0x80 | 0x40, 0x01])

    assert apply_delta(base, delta, max_size=len(base)) == base


def test_copy_reads_second_offset_byte() -> None:
    base = b"a" * 0x100 + b"tail!"
    delta = _header(len(base), 5) + bytes([0x80 | 0x02 | 0x10, 0x01, 0x05])

    assert apply_delta(base, delta, max_size=5) == b"tail!"


def test_empty_delta_result_from_empty_base() -> None:
    assert apply_delta(b"", _header(0, 0), max_size=0) == b""


def test_opcode_zero_raises() -> None:
    delta = _header(3, 0) + b"\x00"

    with pytest.raises(GitFormatError, match="reserved"):
        apply_delta(b"abc", delta, max_size=10)


def test_copy_outside_base_raises() -> None:
    base = b"abc"
    delta = _header(len(base), 5) + bytes([0x91, 2, 5])

    with pytest.raises(GitFormatError, match="past the end of the base"):
        apply_delta(base, delta, max_size=10)


def test_copy_ending_exactly_at_base_end_is_accepted() -> None:
    base = b"abc"
    delta = _header(len(base), 2) + bytes([0x91, 1, 2])

    assert apply_delta(base, delta, max_size=10) == b"bc"


def test_base_size_mismatch_raises() -> None:
    delta = _header(4, 1) + bytes([0x01]) + b"x"

    with pytest.raises(GitFormatError, match="base size"):
        apply_delta(b"abc", delta, max_size=10)


def test_result_longer_than_declared_by_insert_raises() -> None:
    delta = _header(3, 2) + bytes([0x03]) + b"abc"

    with pytest.raises(GitFormatError, match="longer than declared"):
        apply_delta(b"xyz", delta, max_size=10)


def test_result_longer_than_declared_by_copy_raises() -> None:
    base = b"abcdef"
    delta = _header(len(base), 2) + bytes([0x91, 0, 4])

    with pytest.raises(GitFormatError, match="longer than declared"):
        apply_delta(base, delta, max_size=10)


def test_result_shorter_than_declared_raises() -> None:
    delta = _header(3, 5) + bytes([0x02]) + b"ab"

    with pytest.raises(GitFormatError, match="declared 5"):
        apply_delta(b"abc", delta, max_size=10)


def test_declared_size_above_max_size_raises() -> None:
    delta = _header(0, 11)

    with pytest.raises(GitFormatError, match="exceeds"):
        apply_delta(b"", delta, max_size=10)


def test_declared_size_equal_to_max_size_is_accepted() -> None:
    delta = _header(0, 2) + bytes([0x02]) + b"ok"

    assert apply_delta(b"", delta, max_size=2) == b"ok"


def test_negative_max_size_is_a_programming_error() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        apply_delta(b"", _header(0, 0), max_size=-1)


def test_empty_delta_raises() -> None:
    with pytest.raises(GitFormatError, match="truncated"):
        apply_delta(b"", b"", max_size=10)


def test_truncated_insert_raises() -> None:
    delta = _header(0, 5) + bytes([0x05]) + b"ab"

    with pytest.raises(GitFormatError, match="truncated delta insert"):
        apply_delta(b"", delta, max_size=10)


def test_truncated_copy_operands_raise() -> None:
    delta = _header(3, 1) + bytes([0x91])

    with pytest.raises(GitFormatError, match="truncated delta copy"):
        apply_delta(b"abc", delta, max_size=10)


def test_truncated_copy_size_operands_raise() -> None:
    delta = _header(3, 1) + bytes([0xB0, 0x01])

    with pytest.raises(GitFormatError, match="truncated delta copy"):
        apply_delta(b"abc", delta, max_size=10)


def test_make_delta_round_trips_large_target_with_long_copies() -> None:
    base = bytes(range(256)) * 300
    target = base + base[:5000] + b"tail"

    assert apply_delta(base, make_delta(base, target), max_size=len(target)) == target


def test_make_delta_with_empty_base_is_all_inserts() -> None:
    target = b"z" * 300

    assert apply_delta(b"", make_delta(b"", target), max_size=len(target)) == target


@given(base_and_target())
@PROPERTY
def test_make_delta_round_trips(pair: tuple[bytes, bytes]) -> None:
    base, target = pair

    assert apply_delta(base, make_delta(base, target), max_size=len(target)) == target


@given(st.binary(max_size=512))
@PROPERTY
def test_arbitrary_bytes_as_delta_only_succeed_or_raise_format_error(delta: bytes) -> None:
    base = b"0123456789abcdef" * 4
    try:
        result = apply_delta(base, delta, max_size=4096)
    except GitFormatError:
        return
    assert len(result) <= 4096


@given(base_and_target(), st.data())
@PROPERTY
def test_mutated_valid_delta_only_succeeds_or_raises_format_error(
    pair: tuple[bytes, bytes], data: st.DataObject
) -> None:
    base, target = pair
    delta = bytearray(make_delta(base, target))
    if delta and data.draw(st.booleans()):
        index = data.draw(st.integers(0, len(delta) - 1))
        delta[index] ^= data.draw(st.integers(1, 255))
    else:
        delta = delta[: data.draw(st.integers(0, len(delta)))]
    try:
        result = apply_delta(base, bytes(delta), max_size=len(target) + 64)
    except GitFormatError:
        return
    assert len(result) <= len(target) + 64
