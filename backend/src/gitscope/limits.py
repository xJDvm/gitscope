"""Resource caps applied while reading untrusted repositories."""

from dataclasses import dataclass
from typing import Final

MIB: Final = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Limits:
    """Upper bounds that keep reads of a hostile repository finite.

    Attributes:
        max_object_size: Largest decompressed object, in bytes.
        max_delta_depth: Longest allowed delta chain.
        max_commits: Commits visited by a single history walk.
        max_tree_entries: Entries accepted in a single tree object.
        max_ref_count: Refs read from a repository.
        max_packs: Packfiles opened from one object store.
        max_pack_bytes: Largest packfile accepted, in bytes.
        max_total_pack_bytes: Largest total size of the packfiles of one object
            store, in bytes.
        max_total_index_bytes: Largest total size of the index files of one object
            store, in bytes. Index files are kept in memory while the store is read.
        cache_bytes: Memory budget of the object cache.
    """

    max_object_size: int = 64 * MIB
    max_delta_depth: int = 64
    max_commits: int = 5000
    max_tree_entries: int = 100_000
    max_ref_count: int = 10_000
    max_packs: int = 64
    max_pack_bytes: int = 4096 * MIB
    max_total_pack_bytes: int = 8192 * MIB
    max_total_index_bytes: int = 8192 * MIB
    cache_bytes: int = 32 * MIB
