import dataclasses

import pytest

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.limits import MIB, Limits


def test_format_error_keeps_context_attributes() -> None:
    error = GitFormatError("bad delta", oid="ab" * 20, offset=12)

    assert str(error) == "bad delta"
    assert error.message == "bad delta"
    assert error.oid == "ab" * 20
    assert error.offset == 12


def test_format_error_context_defaults_to_none() -> None:
    error = GitFormatError("bad header")

    assert error.oid is None
    assert error.offset is None


def test_object_not_found_is_a_format_error() -> None:
    error = ObjectNotFound("missing", oid="cd" * 20)

    assert isinstance(error, GitFormatError)
    assert error.oid == "cd" * 20


def test_limits_defaults_match_design() -> None:
    limits = Limits()

    assert limits.max_object_size == 64 * MIB
    assert limits.max_delta_depth == 64
    assert limits.max_commits == 5000
    assert limits.max_tree_entries == 100_000
    assert limits.max_ref_count == 10_000
    assert limits.max_packs == 64
    assert limits.max_pack_bytes == 4096 * MIB
    assert limits.max_total_pack_bytes == 8192 * MIB
    assert limits.max_total_index_bytes == 8192 * MIB
    assert limits.cache_bytes == 32 * MIB


def test_limits_are_frozen() -> None:
    limits = Limits()

    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.max_commits = 1  # type: ignore[misc]


def test_limits_accept_overrides() -> None:
    limits = Limits(max_delta_depth=2)

    assert limits.max_delta_depth == 2
    assert limits.max_commits == 5000
