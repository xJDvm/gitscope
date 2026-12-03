import contextlib
import struct

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from packgen import LARGE_FLAG, RAW_OID_LEN, build_idx, build_idx_v1, seal

from gitscope.errors import GitFormatError
from gitscope.idx import PackIndex

PROPERTY = settings(max_examples=100, deadline=None)
NAMES_START = 8 + 1024
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _name(first: int, rest: int) -> bytes:
    """Build a raw object name with a chosen first byte and a unique tail."""
    return bytes([first]) + rest.to_bytes(RAW_OID_LEN - 1, "big")


def _sample_entries() -> list[tuple[bytes, int]]:
    """Entries spread over several fanout buckets, with repeated first bytes."""
    names = [_name(0x20, 1), _name(0x20, 2), _name(0x80, 1), _name(0xFF, 9), _name(0x00, 5)]
    return [(name, 12 + 100 * index) for index, name in enumerate(names)]


def _patch(data: bytes, position: int, value: bytes) -> bytes:
    """Overwrite bytes at ``position`` and return the result."""
    return data[:position] + value + data[position + len(value) :]


def test_lookup_finds_every_listed_oid() -> None:
    entries = _sample_entries()
    index = PackIndex.parse(build_idx(entries))

    for name, offset in entries:
        assert index.lookup(name.hex()) == offset


def test_lookup_of_absent_oid_returns_none() -> None:
    index = PackIndex.parse(build_idx(_sample_entries()))

    assert index.lookup(_name(0x20, 3).hex()) is None
    assert index.lookup(_name(0x7F, 0).hex()) is None
    assert index.lookup("0" * 40) is None
    assert index.lookup("f" * 40) is None


def test_lookup_rejects_malformed_oid() -> None:
    index = PackIndex.parse(build_idx(_sample_entries()))

    for bad in ("", "ABCDEF" + "0" * 34, "0" * 39, "g" * 40):
        with pytest.raises(GitFormatError, match="not an object id"):
            index.lookup(bad)


def test_empty_index_has_no_entries() -> None:
    index = PackIndex.parse(build_idx([]))

    assert len(index) == 0
    assert list(index.offsets()) == []
    assert index.lookup(EMPTY_TREE) is None


def test_len_counts_entries() -> None:
    assert len(PackIndex.parse(build_idx(_sample_entries()))) == 5


def test_offsets_iterates_in_oid_order() -> None:
    entries = _sample_entries()
    index = PackIndex.parse(build_idx(entries))

    expected = sorted((name.hex(), offset) for name, offset in entries)
    assert list(index.offsets()) == expected


def test_large_offsets_come_from_the_64_bit_table() -> None:
    entries = [
        (_name(0x10, 1), 12),
        (_name(0x11, 1), LARGE_FLAG),
        (_name(0x12, 1), 2**31 + 5),
        (_name(0x13, 1), 2**40 + 7),
        (_name(0x14, 1), 2**63 - 1),
    ]
    index = PackIndex.parse(build_idx(entries))

    for name, offset in entries:
        assert index.lookup(name.hex()) == offset
    assert [offset for _, offset in index.offsets()] == [
        12,
        LARGE_FLAG,
        2**31 + 5,
        2**40 + 7,
        2**63 - 1,
    ]


def test_pack_checksum_is_returned_from_the_trailer() -> None:
    pack_checksum = bytes(range(RAW_OID_LEN))
    index = PackIndex.parse(build_idx(_sample_entries(), pack_checksum=pack_checksum))

    assert index.pack_checksum == pack_checksum


def test_version_1_index_is_rejected() -> None:
    with pytest.raises(GitFormatError, match="unsupported idx version"):
        PackIndex.parse(build_idx_v1(_sample_entries()))


def test_magic_with_version_1_is_rejected() -> None:
    body = b"\xfftOc" + struct.pack(">I", 1) + build_idx(_sample_entries())[8:-20]

    with pytest.raises(GitFormatError, match="unsupported idx version 1"):
        PackIndex.parse(seal(body))


def test_decreasing_fanout_is_rejected() -> None:
    data = build_idx(_sample_entries())
    # Entry 255 is the object count; making entry 254 larger breaks monotonicity.
    patched = _patch(data[:-20], 8 + 4 * 254, struct.pack(">I", 6))

    with pytest.raises(GitFormatError, match="fanout is not non-decreasing"):
        PackIndex.parse(seal(patched))


def test_fanout_that_disagrees_with_sha_table_is_rejected() -> None:
    # Only the 0x00 name sorts below 0x20, so the true count is one. Claiming two
    # keeps the table monotone (2 <= 3) but contradicts the SHA table.
    data = build_idx(_sample_entries())
    patched = _patch(data[:-20], 8 + 4 * 0x1F, struct.pack(">I", 2))

    with pytest.raises(GitFormatError, match="fanout does not match"):
        PackIndex.parse(seal(patched))


@pytest.mark.parametrize(
    "replacement",
    [
        pytest.param("swap", id="out-of-order"),
        pytest.param("duplicate", id="duplicate"),
    ],
)
def test_unsorted_sha_table_is_rejected(replacement: str) -> None:
    entries = [(_name(0x20, 1), 12), (_name(0x20, 2), 40), (_name(0x80, 1), 80)]
    data = build_idx(entries)
    first, second = data[NAMES_START : NAMES_START + 20], data[NAMES_START + 20 : NAMES_START + 40]
    if replacement == "swap":
        patched = _patch(data[:-20], NAMES_START, second + first)
    else:
        patched = _patch(data[:-20], NAMES_START + 20, first)

    with pytest.raises(GitFormatError, match="not strictly increasing"):
        PackIndex.parse(seal(patched))


def test_corrupt_trailer_is_rejected() -> None:
    data = build_idx(_sample_entries())
    for position in (-1, -21):
        flipped = bytearray(data)
        flipped[position] ^= 0x01

        with pytest.raises(GitFormatError, match="checksum"):
            PackIndex.parse(bytes(flipped))


@pytest.mark.parametrize("cut", [0, 4, 8, 100, 1031, -1, -20, -21])
def test_truncated_index_is_rejected(cut: int) -> None:
    data = build_idx(_sample_entries())
    truncated = data[:cut]

    with pytest.raises(GitFormatError):
        PackIndex.parse(truncated)


def test_trailing_bytes_are_rejected() -> None:
    data = build_idx(_sample_entries())

    with pytest.raises(GitFormatError):
        PackIndex.parse(data + b"\0" * 8)


def test_offset_inside_pack_header_is_rejected() -> None:
    data = build_idx([(_name(0x20, 1), 5)])

    with pytest.raises(GitFormatError, match="inside the pack header"):
        PackIndex.parse(data)


def test_large_offset_slot_out_of_range_is_rejected() -> None:
    entries = [(_name(0x20, 1), 2**31 + 1)]
    data = build_idx(entries)
    # One large entry exists, so slot 1 is out of range. The single offset slot
    # follows the one-entry SHA table (20 bytes) and CRC table (4 bytes).
    offset_position = NAMES_START + 20 + 4
    patched = _patch(data[:-20], offset_position, struct.pack(">I", LARGE_FLAG | 1))

    with pytest.raises(GitFormatError, match="large offset is out of range"):
        PackIndex.parse(seal(patched))


@given(
    st.dictionaries(
        st.binary(min_size=RAW_OID_LEN, max_size=RAW_OID_LEN),
        st.integers(min_value=12, max_value=2**63 - 1),
        max_size=40,
    )
)
@PROPERTY
def test_random_index_round_trips(mapping: dict[bytes, int]) -> None:
    entries = list(mapping.items())
    index = PackIndex.parse(build_idx(entries))

    assert len(index) == len(entries)
    for name, offset in entries:
        assert index.lookup(name.hex()) == offset
    assert list(index.offsets()) == sorted((name.hex(), offset) for name, offset in entries)


@given(st.binary(max_size=2048))
@PROPERTY
def test_arbitrary_bytes_raise_only_format_errors(data: bytes) -> None:
    with contextlib.suppress(GitFormatError):
        PackIndex.parse(data)


@given(
    st.lists(st.integers(min_value=0, max_value=255), min_size=1, max_size=8),
    st.integers(min_value=0, max_value=2**32 - 1),
)
@PROPERTY
def test_mutated_index_raises_only_format_errors(flips: list[int], seed: int) -> None:
    data = bytearray(build_idx(_sample_entries()))
    body_len = len(data) - 20
    for step, value in enumerate(flips):
        position = (seed * (step + 1) + value * 31) % body_len
        data[position] ^= value or 1
    resealed = seal(bytes(data[:body_len]))

    with contextlib.suppress(GitFormatError):
        PackIndex.parse(resealed)
