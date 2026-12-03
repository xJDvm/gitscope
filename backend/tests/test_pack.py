import os
import random
import tracemalloc
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from blocking import raised_without_blocking
from deltagen import make_delta
from hypothesis import given, settings
from hypothesis import strategies as st
from packgen import (
    FullObject,
    OfsDelta,
    PackItem,
    RawEntry,
    RefDelta,
    SyntheticPack,
    build_idx,
    encode_ofs_distance,
    index_for,
    seal,
    write_pack,
)

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.idx import PackIndex
from gitscope.limits import MIB, Limits
from gitscope.objects import ObjectKind, Oid, RawObject, oid_of
from gitscope.pack import DeltaBudget, Pack, RefResolver

PROPERTY = settings(max_examples=100, deadline=None)
MISSING = "f" * 40


def _unresolvable(oid: Oid, _budget: DeltaBudget) -> RawObject:
    """Resolver for packs whose REF_DELTA bases are all inside the pack."""
    raise ObjectNotFound(f"{oid} is not available", oid=oid)


def _open_bytes(
    directory: Path,
    pack_data: bytes,
    idx_data: bytes,
    *,
    limits: Limits | None = None,
    resolve_ref: RefResolver = _unresolvable,
    name: str = "pack",
) -> Pack:
    """Write a pack file to ``directory`` and open it against ``idx_data``."""
    pack_path = directory / f"{name}.pack"
    pack_path.write_bytes(pack_data)
    idx = PackIndex.parse(idx_data)
    return Pack.open(pack_path, idx, Limits() if limits is None else limits, resolve_ref)


def _open(
    directory: Path,
    pack: SyntheticPack,
    oids: Sequence[Oid],
    *,
    limits: Limits | None = None,
    resolve_ref: RefResolver = _unresolvable,
    name: str = "pack",
) -> Pack:
    """Open a synthetic pack with an index that lists ``oids`` at its offsets."""
    return _open_bytes(
        directory,
        pack.data,
        index_for(pack, oids),
        limits=limits,
        resolve_ref=resolve_ref,
        name=name,
    )


def _ofs_chain(bodies: Sequence[bytes]) -> tuple[list[PackItem], list[Oid]]:
    """Store ``bodies[0]`` whole and every later body as an OFS delta of its predecessor."""
    items: list[PackItem] = [FullObject("blob", bodies[0])]
    for index in range(1, len(bodies)):
        items.append(OfsDelta(base=index - 1, delta=make_delta(bodies[index - 1], bodies[index])))
    return items, [oid_of("blob", body) for body in bodies]


def _numbered_bodies(count: int) -> list[bytes]:
    """Distinct blob bodies, so that every object gets its own index entry."""
    return [index.to_bytes(4, "big") for index in range(count)]


@pytest.mark.parametrize("kind", ["commit", "tree", "blob", "tag"])
def test_full_object_is_read_by_offset_and_by_id(tmp_path: Path, kind: ObjectKind) -> None:
    body = b"object body\n"
    oid = oid_of(kind, body)
    pack = write_pack([FullObject(kind, body)])
    opened = _open(tmp_path, pack, [oid])

    assert opened.read_at(pack.offsets[0]) == (kind, body)
    assert opened.read(oid) == RawObject(oid=oid, kind=kind, body=body)


def test_empty_full_object_is_read(tmp_path: Path) -> None:
    oid = oid_of("blob", b"")
    opened = _open(tmp_path, write_pack([FullObject("blob", b"")]), [oid])

    assert opened.read(oid) == RawObject(oid=oid, kind="blob", body=b"")


def test_ofs_chain_of_three_deltas_is_resolved(tmp_path: Path) -> None:
    bodies = [b"line one\n", b"line one\nline two\n", b"line one\nline two\nthree\n"]
    bodies.append(bodies[-1] + b"four\n")
    items, oids = _ofs_chain(bodies)
    opened = _open(tmp_path, write_pack(items), oids)

    for oid, body in zip(oids, bodies, strict=True):
        assert opened.read(oid).body == body


def test_delta_inherits_the_kind_of_its_base(tmp_path: Path) -> None:
    base = b"tree-like body"
    target = b"tree-like body, edited"
    pack = write_pack([FullObject("tree", base), OfsDelta(0, make_delta(base, target))])
    oid = oid_of("tree", target)
    opened = _open(tmp_path, pack, [oid_of("tree", base), oid])

    assert opened.read(oid) == RawObject(oid=oid, kind="tree", body=target)


def test_ofs_distance_needing_several_bytes_is_resolved(tmp_path: Path) -> None:
    filler = random.Random(7).randbytes(20_000)
    base = b"base of a long-distance delta\n" * 4
    target = base + b"tail\n"
    pack = write_pack(
        [
            FullObject("blob", base),
            FullObject("blob", filler),
            OfsDelta(base=0, delta=make_delta(base, target)),
        ]
    )
    assert pack.offsets[2] - pack.offsets[0] > 2**14
    oids = [oid_of("blob", base), oid_of("blob", filler), oid_of("blob", target)]
    opened = _open(tmp_path, pack, oids)

    assert opened.read(oid_of("blob", target)).body == target


def test_ref_delta_base_in_another_pack_is_resolved_through_the_resolver(tmp_path: Path) -> None:
    base = b"base stored in the other pack\n"
    target = base + b"and the delta adds this\n"
    base_oid = oid_of("blob", base)
    other_pack = _open(tmp_path, write_pack([FullObject("blob", base)]), [base_oid], name="other")
    requested: list[Oid] = []

    def resolve(oid: Oid, budget: DeltaBudget) -> RawObject:
        requested.append(oid)
        return other_pack.read(oid, budget=budget)

    pack = write_pack([RefDelta(base=base_oid, delta=make_delta(base, target))])
    subject = _open(tmp_path, pack, [oid_of("blob", target)], resolve_ref=resolve, name="subject")

    assert subject.read(oid_of("blob", target)).body == target
    assert requested == [base_oid]


def test_ref_delta_base_in_the_same_pack_does_not_use_the_resolver(tmp_path: Path) -> None:
    base = b"local base\n"
    target = b"local base, extended\n"
    base_oid = oid_of("blob", base)

    def resolve(oid: Oid, _budget: DeltaBudget) -> RawObject:
        raise AssertionError(f"resolver called for {oid}")

    pack = write_pack([FullObject("blob", base), RefDelta(base_oid, make_delta(base, target))])
    opened = _open(tmp_path, pack, [base_oid, oid_of("blob", target)], resolve_ref=resolve)

    assert opened.read(oid_of("blob", target)).body == target


def test_ref_delta_chain_inside_the_pack_is_resolved(tmp_path: Path) -> None:
    bodies = _numbered_bodies(4)
    items: list[PackItem] = [FullObject("blob", bodies[0])]
    for index in range(1, len(bodies)):
        base_oid = oid_of("blob", bodies[index - 1])
        items.append(RefDelta(base_oid, make_delta(bodies[index - 1], bodies[index])))
    oids = [oid_of("blob", body) for body in bodies]
    opened = _open(tmp_path, write_pack(items), oids)

    assert opened.read(oids[-1]).body == bodies[-1]


def test_two_ref_deltas_that_name_each_other_form_a_cycle(tmp_path: Path) -> None:
    first, second = "a" * 40, "b" * 40
    pack = write_pack(
        [
            RefDelta(base=second, delta=make_delta(b"x", b"y")),
            RefDelta(base=first, delta=make_delta(b"x", b"y")),
        ]
    )
    opened = _open(tmp_path, pack, [first, second])

    with pytest.raises(GitFormatError, match="cycle"):
        opened.read(first)


def test_ref_delta_naming_itself_is_a_cycle(tmp_path: Path) -> None:
    self_oid = "c" * 40
    pack = write_pack([RefDelta(base=self_oid, delta=make_delta(b"x", b"y"))])
    opened = _open(tmp_path, pack, [self_oid])

    with pytest.raises(GitFormatError, match="cycle"):
        opened.read(self_oid)


def test_cycle_across_two_packs_is_detected(tmp_path: Path) -> None:
    first, second = "a" * 40, "b" * 40
    left = write_pack([RefDelta(base=second, delta=make_delta(b"x", b"y"))])
    right = write_pack([RefDelta(base=first, delta=make_delta(b"x", b"y"))])

    def resolve_left(oid: Oid, budget: DeltaBudget) -> RawObject:
        return pack_right.read(oid, budget=budget)

    def resolve_right(oid: Oid, budget: DeltaBudget) -> RawObject:
        return pack_left.read(oid, budget=budget)

    pack_left = _open(tmp_path, left, [first], resolve_ref=resolve_left, name="left")
    pack_right = _open(tmp_path, right, [second], resolve_ref=resolve_right, name="right")

    with pytest.raises(GitFormatError, match="cycle"):
        pack_left.read(first)


def test_chain_of_64_deltas_is_accepted(tmp_path: Path) -> None:
    bodies = _numbered_bodies(65)
    items, oids = _ofs_chain(bodies)
    opened = _open(tmp_path, write_pack(items), oids)

    assert opened.read(oids[-1]).body == bodies[-1]


def test_chain_of_65_deltas_is_rejected(tmp_path: Path) -> None:
    bodies = _numbered_bodies(66)
    items, oids = _ofs_chain(bodies)
    opened = _open(tmp_path, write_pack(items), oids)

    with pytest.raises(GitFormatError, match="longer than 64 deltas"):
        opened.read(oids[-1])


def test_chain_longer_than_a_lowered_limit_is_rejected(tmp_path: Path) -> None:
    bodies = _numbered_bodies(4)
    items, oids = _ofs_chain(bodies)
    opened = _open(tmp_path, write_pack(items), oids, limits=Limits(max_delta_depth=2))

    with pytest.raises(GitFormatError, match="longer than 2 deltas"):
        opened.read(oids[-1])
    assert opened.read(oids[2]).body == bodies[2]


def test_ofs_distance_of_zero_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([RawEntry(6, make_delta(b"x", b"y"), encode_ofs_distance(0))])
    opened = _open(tmp_path, pack, [MISSING])

    with pytest.raises(GitFormatError, match="OFS_DELTA base lies outside the pack"):
        opened.read_at(pack.offsets[0])


def test_ofs_distance_reaching_before_the_first_entry_is_rejected(tmp_path: Path) -> None:
    # The first entry starts at offset 12, so a distance of 12 would name the header.
    pack = write_pack([RawEntry(6, make_delta(b"x", b"y"), encode_ofs_distance(12))])
    opened = _open(tmp_path, pack, [MISSING])

    with pytest.raises(GitFormatError, match="OFS_DELTA base lies outside the pack"):
        opened.read_at(pack.offsets[0])


def test_ofs_distance_past_the_start_of_the_pack_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([RawEntry(6, make_delta(b"x", b"y"), encode_ofs_distance(10**6))])
    opened = _open(tmp_path, pack, [MISSING])

    with pytest.raises(GitFormatError, match="OFS_DELTA base lies outside the pack"):
        opened.read_at(pack.offsets[0])


@pytest.mark.parametrize("type_code", [0, 5])
def test_reserved_entry_types_are_rejected(tmp_path: Path, type_code: int) -> None:
    pack = write_pack([RawEntry(type_code, b"payload")])
    opened = _open(tmp_path, pack, [MISSING])

    with pytest.raises(GitFormatError, match=f"unsupported pack entry type {type_code}"):
        opened.read_at(pack.offsets[0])


def test_index_checksum_that_differs_from_the_pack_trailer_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([FullObject("blob", b"x")])
    idx_data = build_idx([(bytes.fromhex(MISSING), pack.offsets[0])], pack_checksum=bytes(20))

    with pytest.raises(GitFormatError, match="does not match the index"):
        _open_bytes(tmp_path, pack.data, idx_data)


def test_pack_content_change_is_caught_by_the_trailer(tmp_path: Path) -> None:
    pack = write_pack([FullObject("blob", b"x")])
    corrupted = bytearray(pack.data)
    corrupted[-21] ^= 1

    with pytest.raises(GitFormatError, match="does not match its contents"):
        _open_bytes(tmp_path, bytes(corrupted), index_for(pack, [MISSING]))


@pytest.mark.parametrize(
    "declared",
    [pytest.param(3, id="pack-declares-more"), pytest.param(1, id="pack-declares-fewer")],
)
def test_object_count_that_differs_from_the_index_is_rejected(
    tmp_path: Path, declared: int
) -> None:
    items: list[PackItem] = [FullObject("blob", b"one"), FullObject("blob", b"two")]
    pack = write_pack(items, count=declared)
    oids = [oid_of("blob", b"one"), oid_of("blob", b"two")]

    with pytest.raises(GitFormatError, match="objects but the index lists 2"):
        _open_bytes(tmp_path, pack.data, index_for(pack, oids))


def test_version_3_pack_is_accepted_and_version_4_is_rejected(tmp_path: Path) -> None:
    body = b"versioned\n"
    oid = oid_of("blob", body)
    version_3 = write_pack([FullObject("blob", body)], version=3)
    assert _open(tmp_path, version_3, [oid], name="v3").read(oid).body == body

    version_4 = write_pack([FullObject("blob", body)], version=4)
    with pytest.raises(GitFormatError, match="not a version 2 or 3 pack"):
        _open(tmp_path, version_4, [oid], name="v4")


def test_file_shorter_than_header_and_trailer_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([])

    with pytest.raises(GitFormatError, match="pack is truncated"):
        _open_bytes(tmp_path, pack.data[:31], index_for(pack, []))


def test_entry_whose_zlib_stream_is_cut_short_is_rejected(tmp_path: Path) -> None:
    body = b"abcdefgh" * 40
    oid = oid_of("blob", body)
    pack = write_pack([FullObject("blob", body)])
    cut = seal(pack.data[:-25])
    opened = _open_bytes(tmp_path, cut, index_for(SyntheticPack(cut, pack.offsets), [oid]))

    with pytest.raises(GitFormatError, match="truncated"):
        opened.read(oid)


def test_declared_size_above_max_object_size_is_rejected(tmp_path: Path) -> None:
    body = b"0123456789ab"
    pack = write_pack([FullObject("blob", body)])
    opened = _open(tmp_path, pack, [oid_of("blob", body)], limits=Limits(max_object_size=10))

    with pytest.raises(GitFormatError, match="exceeds max_object_size"):
        opened.read_at(pack.offsets[0])


def test_object_of_exactly_max_object_size_is_accepted(tmp_path: Path) -> None:
    body = b"0123456789"
    pack = write_pack([FullObject("blob", body)])
    opened = _open(tmp_path, pack, [oid_of("blob", body)], limits=Limits(max_object_size=10))

    assert opened.read_at(pack.offsets[0]) == ("blob", body)


def test_delta_stream_above_the_size_bound_is_rejected_before_inflating(tmp_path: Path) -> None:
    # Two bytes per output byte plus the overhead allowance: 2 * 10 + 32 = 52.
    pack = write_pack([RawEntry(7, bytes(53), bytes(20))])
    opened = _open(tmp_path, pack, [MISSING], limits=Limits(max_object_size=10))

    with pytest.raises(GitFormatError, match="delta size 53 exceeds 52 bytes"):
        opened.read_at(pack.offsets[0])


def test_delta_result_above_max_object_size_is_rejected(tmp_path: Path) -> None:
    base = b"12345678"
    target = b"123456789012"
    pack = write_pack([FullObject("blob", base), OfsDelta(0, make_delta(base, target))])
    oids = [oid_of("blob", base), oid_of("blob", target)]
    opened = _open(tmp_path, pack, oids, limits=Limits(max_object_size=10))

    with pytest.raises(GitFormatError, match="exceeds 10 bytes"):
        opened.read(oid_of("blob", target))


def test_delta_payloads_of_a_chain_share_one_budget(tmp_path: Path) -> None:
    # The budget is 2 * 1000 + 32 = 2032 bytes; the first delta leaves 532 of it.
    base = b"x"
    pack = write_pack(
        [FullObject("blob", base), OfsDelta(0, bytes(1500)), OfsDelta(1, bytes(1500))]
    )
    oids = [oid_of("blob", base), "1" * 40, "2" * 40]
    opened = _open(tmp_path, pack, oids, limits=Limits(max_object_size=1000))

    with pytest.raises(GitFormatError, match="exceeds 532 bytes left"):
        opened.read_at(pack.offsets[2])


def test_chain_of_large_zero_deltas_is_rejected_without_exhausting_memory(tmp_path: Path) -> None:
    # Each delta inflates to 1 MiB of zeros but compresses to about 1 KiB. Only two
    # fit in the 2 MiB budget of a 1 MiB limit; the rest must be refused unread.
    count = 40
    base = b"x"
    items: list[PackItem] = [FullObject("blob", base)]
    items += [OfsDelta(index, bytes(MIB)) for index in range(count)]
    pack = write_pack(items)
    oids = [oid_of("blob", base)] + [f"{index:040x}" for index in range(1, count + 1)]
    opened = _open(tmp_path, pack, oids, limits=Limits(max_object_size=MIB))

    tracemalloc.start()
    try:
        with pytest.raises(GitFormatError, match="exceeds 32 bytes left"):
            opened.read_at(pack.offsets[-1])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 8 * MIB


def test_delta_declared_above_the_whole_budget_is_refused_before_inflating(tmp_path: Path) -> None:
    base = b"x"
    pack = write_pack([FullObject("blob", base), OfsDelta(0, bytes(10 * MIB))])
    oids = [oid_of("blob", base), "1" * 40]
    opened = _open(tmp_path, pack, oids, limits=Limits(max_object_size=MIB))

    tracemalloc.start()
    try:
        with pytest.raises(GitFormatError, match=f"exceeds {2 * MIB + 32} bytes left"):
            opened.read_at(pack.offsets[1])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 4 * MIB


def test_pack_deleted_after_opening_is_a_format_error(tmp_path: Path) -> None:
    body = b"gone\n"
    pack = write_pack([FullObject("blob", body)])
    opened = _open(tmp_path, pack, [oid_of("blob", body)])
    (tmp_path / "pack.pack").unlink()

    with pytest.raises(GitFormatError, match="cannot read pack entry"):
        opened.read_at(pack.offsets[0])


def test_pack_path_that_is_a_directory_is_a_format_error(tmp_path: Path) -> None:
    body = b"dir\n"
    pack = write_pack([FullObject("blob", body)])
    index = PackIndex.parse(index_for(pack, [oid_of("blob", body)]))
    (tmp_path / "dir.pack").mkdir()

    with pytest.raises(GitFormatError, match="dir.pack is not a regular file"):
        Pack.open(tmp_path / "dir.pack", index, Limits(), _unresolvable)


def test_read_of_an_unlisted_id_raises_object_not_found(tmp_path: Path) -> None:
    pack = write_pack([FullObject("blob", b"listed\n")])
    opened = _open(tmp_path, pack, [oid_of("blob", b"listed\n")])

    with pytest.raises(ObjectNotFound):
        opened.read(MISSING)


def test_content_that_does_not_hash_to_its_listed_id_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([FullObject("blob", b"actual\n")])
    opened = _open(tmp_path, pack, [oid_of("blob", b"claimed\n")])

    with pytest.raises(GitFormatError, match="does not hash"):
        opened.read(oid_of("blob", b"claimed\n"))


def test_missing_ref_base_propagates_the_resolver_error(tmp_path: Path) -> None:
    pack = write_pack([RefDelta(base=MISSING, delta=make_delta(b"x", b"y"))])
    opened = _open(tmp_path, pack, [oid_of("blob", b"y")])

    with pytest.raises(ObjectNotFound):
        opened.read(oid_of("blob", b"y"))


@pytest.mark.parametrize("offset", [0, 11, 10_000])
def test_offset_outside_the_entry_area_is_rejected(tmp_path: Path, offset: int) -> None:
    pack = write_pack([FullObject("blob", b"x")])
    opened = _open(tmp_path, pack, [oid_of("blob", b"x")])

    with pytest.raises(GitFormatError, match="outside the entry area"):
        opened.read_at(offset)


@given(st.lists(st.binary(max_size=300), min_size=2, max_size=8, unique=True))
@PROPERTY
def test_random_ofs_chains_resolve_to_their_targets(bodies: list[bytes]) -> None:
    items, oids = _ofs_chain(bodies)
    with TemporaryDirectory() as directory:
        opened = _open(Path(directory), write_pack(items), oids)

        for oid, body in zip(oids, bodies, strict=True):
            assert opened.read(oid).body == body


@given(st.data())
@PROPERTY
def test_any_single_byte_change_is_caught_by_the_checksums(data: st.DataObject) -> None:
    body = b"payload " * 10
    pack = write_pack([FullObject("blob", body)])
    position = data.draw(st.integers(0, len(pack.data) - 1))
    flip = data.draw(st.integers(1, 255))
    mutated = bytearray(pack.data)
    mutated[position] ^= flip
    idx_data = index_for(pack, [oid_of("blob", body)])
    with TemporaryDirectory() as directory, pytest.raises(GitFormatError):
        _open_bytes(Path(directory), bytes(mutated), idx_data)


def test_pack_larger_than_max_pack_bytes_is_rejected(tmp_path: Path) -> None:
    pack = write_pack([FullObject("blob", b"x")])
    too_small = Limits(max_pack_bytes=len(pack.data) - 1)

    with pytest.raises(GitFormatError, match=f"pack is larger than {len(pack.data) - 1} bytes"):
        _open(tmp_path, pack, [oid_of("blob", b"x")], limits=too_small)


def test_pack_of_exactly_max_pack_bytes_is_accepted(tmp_path: Path) -> None:
    body = b"x"
    pack = write_pack([FullObject("blob", body)])
    exact = Limits(max_pack_bytes=len(pack.data))

    assert (
        _open(tmp_path, pack, [oid_of("blob", body)], limits=exact).read(oid_of("blob", body)).body
        == body
    )


def test_delta_budget_is_released_after_each_delta_is_applied(tmp_path: Path) -> None:
    # Each literal delta is about 1 KB, so the 2032-byte budget of a 1000-byte limit
    # holds two of them at once but not three. Reads that share one budget must
    # therefore hand the bytes back after every delta.
    base = random.Random(1).randbytes(1000)
    targets = [random.Random(index).randbytes(1000) for index in range(2, 5)]
    items: list[PackItem] = [FullObject("blob", base)]
    items += [OfsDelta(0, make_delta(base, target)) for target in targets]
    pack = write_pack(items)
    oids = [oid_of("blob", target) for target in targets]
    opened = _open(
        tmp_path, pack, [oid_of("blob", base), *oids], limits=Limits(max_object_size=1000)
    )
    budget = DeltaBudget(Limits(max_object_size=1000))

    for offset, target in zip(pack.offsets[1:], targets, strict=True):
        assert opened.read_at(offset, budget=budget) == ("blob", target)
    assert budget.remaining == 2 * 1000 + 32


def test_failed_inflate_gives_back_its_budget_charge(tmp_path: Path) -> None:
    base = b"x"
    delta = make_delta(base, random.Random(3).randbytes(300))
    pack = write_pack([FullObject("blob", base), OfsDelta(0, delta)])
    cut = seal(pack.data[:-25])
    oids = [oid_of("blob", base), "1" * 40]
    opened = _open_bytes(tmp_path, cut, index_for(SyntheticPack(cut, pack.offsets), oids))
    budget = DeltaBudget(Limits())
    before = budget.remaining

    with pytest.raises(GitFormatError, match="truncated"):
        opened.read_at(pack.offsets[1], budget=budget)
    assert budget.remaining == before


@given(
    st.lists(
        st.tuples(st.booleans(), st.integers(min_value=0, max_value=300)),
        max_size=60,
    )
)
@PROPERTY
def test_delta_budget_tracks_the_live_bytes_it_has_lent(ops: list[tuple[bool, int]]) -> None:
    limit = 2 * 100 + 32  # 2 * max_object_size + the allowance for delta overhead
    budget = DeltaBudget(Limits(max_object_size=100))
    live: list[int] = []
    for charge, size in ops:
        if not charge:
            if live:
                budget.release(live.pop())
        elif size <= budget.remaining:
            budget.charge(size, 0)
            live.append(size)
        else:
            with pytest.raises(GitFormatError, match="delta budget"):
                budget.charge(size, 0)
        assert budget.remaining == limit - sum(live)


def test_pack_path_that_is_a_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    body = b"fifo\n"
    pack = write_pack([FullObject("blob", body)])
    index = PackIndex.parse(index_for(pack, [oid_of("blob", body)]))
    fifo = tmp_path / "pack.pack"
    os.mkfifo(fifo)

    error = raised_without_blocking(lambda: Pack.open(fifo, index, Limits(), _unresolvable))

    assert isinstance(error, GitFormatError)
    assert "pack.pack is not a regular file" in str(error)


def test_pack_replaced_by_a_fifo_after_open_is_rejected_without_blocking(tmp_path: Path) -> None:
    body = b"swapped\n"
    oid = oid_of("blob", body)
    pack = write_pack([FullObject("blob", body)])
    opened = _open(tmp_path, pack, [oid])
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    os.replace(fifo, tmp_path / "pack.pack")
    first_entry = 12

    error = raised_without_blocking(lambda: opened.read_at(first_entry))

    assert isinstance(error, GitFormatError)
