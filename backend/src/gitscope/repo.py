"""Object store of a git repository: loose objects, packfiles and a bounded cache.

``Repository.open`` accepts a work tree (``path/.git``) or a bare repository.
Packs are opened on first use from ``objects/pack/*.idx`` and their matching
``.pack`` files. Objects are looked up in the packs first and then among the
loose objects. A ``REF_DELTA`` whose base lives in another pack is resolved
through the repository, and the number of such hops is bounded by
``limits.max_delta_depth``.
"""

import itertools
import os
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from gitscope.errors import GitFormatError
from gitscope.fsio import NotRegularFileError, read_regular, regular_size
from gitscope.idx import PackIndex
from gitscope.limits import MIB, Limits
from gitscope.objects import (
    Commit,
    ObjectKind,
    Oid,
    RawObject,
    Tag,
    TreeEntry,
    is_oid,
    parse_commit,
    parse_tag,
    parse_tree,
    read_loose,
)
from gitscope.pack import DeltaBudget, Pack
from gitscope.refs import Refs, read_refs

_DEFAULT_LIMITS: Final = Limits()
_MAX_PEEL_TAGS: Final = 10
_MAX_INDEX_BYTES: Final = 256 * MIB
# Entries visited across objects/ and its fan-out directories in one walk of the loose store.
_MAX_LOOSE_ENTRIES: Final = 1_000_000
# Bookkeeping charged for every cached object, so that empty bodies still count.
_ENTRY_OVERHEAD: Final = 128


class _ObjectCache:
    """Least-recently-used cache of objects bounded by the bytes they occupy.

    An entry costs its body length plus a fixed overhead. An object whose cost
    alone exceeds the capacity is not cached.
    """

    def __init__(self, capacity: int) -> None:
        """Create an empty cache.

        Args:
            capacity: Largest total cost the cache may hold, in bytes.
        """
        self._capacity = capacity
        self._entries: OrderedDict[Oid, RawObject] = OrderedDict()
        self._used = 0

    @property
    def used(self) -> int:
        """Total cost of the cached entries, in bytes."""
        return self._used

    def get(self, oid: Oid) -> RawObject | None:
        """Return the cached object for ``oid`` and mark it as most recently used."""
        obj = self._entries.get(oid)
        if obj is not None:
            self._entries.move_to_end(oid)
        return obj

    def put(self, obj: RawObject) -> None:
        """Cache ``obj``, evicting the least recently used entries to make room."""
        cost = _cost(obj)
        if cost > self._capacity:
            return
        if obj.oid in self._entries:
            self._entries.move_to_end(obj.oid)
            return
        self._entries[obj.oid] = obj
        self._used += cost
        while self._used > self._capacity:
            _, evicted = self._entries.popitem(last=False)
            self._used -= _cost(evicted)


def _cost(obj: RawObject) -> int:
    """Return the number of bytes an object charges against the cache budget."""
    return len(obj.body) + _ENTRY_OVERHEAD


class Repository:
    """A git repository whose objects and refs can be read.

    Instances are created with :meth:`open`. Packs are loaded lazily, and
    objects read through :meth:`read` are kept in a cache bounded by
    ``limits.cache_bytes``.

    An instance mutates its cache, its lazily loaded packs and its cross-pack
    depth counter without locking, so it is not thread-safe; use one instance
    per thread or serialise calls externally.
    """

    def __init__(self, git_dir: Path, limits: Limits) -> None:
        """Bind a git directory to its object store.

        Use :meth:`open` instead; it locates the git directory.

        Args:
            git_dir: The ``.git`` directory or the bare repository directory.
            limits: Caps applied while reading the repository.
        """
        self._git_dir = git_dir
        self._limits = limits
        self._cache = _ObjectCache(limits.cache_bytes)
        self._packs: list[tuple[PackIndex, Pack]] | None = None
        # Number of cross-pack base resolutions currently on the stack. Shared
        # mutable state: it is not guarded against concurrent callers.
        self._base_depth = 0

    @classmethod
    def open(cls, path: Path, *, limits: Limits = _DEFAULT_LIMITS) -> "Repository":
        """Open the repository at ``path``.

        Args:
            path: A work tree containing ``.git``, or a bare repository.
            limits: Caps applied while reading the repository.

        Returns:
            The repository. Nothing beyond the directory layout is read yet.

        Raises:
            GitFormatError: If ``path/.git`` is a file (gitdir pointers are not
                supported), if ``path`` is neither a work tree nor a bare
                repository, or if the layout cannot be inspected.
        """
        dot_git = path / ".git"
        try:
            if dot_git.is_file():
                raise GitFormatError(".git files (gitdir pointers) are not supported")
            if dot_git.is_dir():
                return cls(dot_git, limits)
            if (path / "HEAD").is_file() and (path / "objects").is_dir():
                return cls(path, limits)
        except OSError as exc:
            raise GitFormatError("cannot inspect the repository path") from exc
        raise GitFormatError("not a git repository")

    @property
    def cached_bytes(self) -> int:
        """Bytes currently charged against the object cache budget."""
        return self._cache.used

    def refs(self) -> Refs:
        """Read the refs of the repository.

        Returns:
            The refs as read by :func:`gitscope.refs.read_refs`.
        """
        return read_refs(self._git_dir, limits=self._limits)

    def read(self, oid: Oid) -> RawObject:
        """Read an object by id, from the packs or the loose store.

        Args:
            oid: Object id as 40 lowercase hexadecimal digits.

        Returns:
            The object, whose body hashes to ``oid``.

        Raises:
            ObjectNotFound: If the object is in neither the packs nor the loose store.
            GitFormatError: If ``oid`` is malformed or the object is corrupt.
        """
        return self._read(oid, DeltaBudget(self._limits))

    def _read(self, oid: Oid, budget: DeltaBudget) -> RawObject:
        """Read an object by id, charging its delta payloads to ``budget``.

        Args:
            oid: Object id as 40 lowercase hexadecimal digits.
            budget: Delta budget of the top-level read this call belongs to.

        Raises:
            ObjectNotFound: If the object is in neither the packs nor the loose store.
            GitFormatError: If ``oid`` is malformed or the object is corrupt.
        """
        if not is_oid(oid):
            raise GitFormatError(f"not an object id: {oid!r}")
        cached = self._cache.get(oid)
        if cached is not None:
            return cached
        obj = self._read_stored(oid, budget)
        self._cache.put(obj)
        return obj

    def commit(self, oid: Oid) -> Commit:
        """Read and parse a commit.

        Raises:
            ObjectNotFound: If the object does not exist.
            GitFormatError: If the object is not a commit or is malformed.
        """
        return parse_commit(self._expect(oid, "commit"))

    def tree(self, oid: Oid) -> list[TreeEntry]:
        """Read and parse a tree.

        Raises:
            ObjectNotFound: If the object does not exist.
            GitFormatError: If the object is not a tree or is malformed.
        """
        return parse_tree(self._expect(oid, "tree"), limits=self._limits)

    def tag(self, oid: Oid) -> Tag:
        """Read and parse an annotated tag.

        Raises:
            ObjectNotFound: If the object does not exist.
            GitFormatError: If the object is not a tag or is malformed.
        """
        return parse_tag(self._expect(oid, "tag"))

    def peel(self, oid: Oid) -> Oid:
        """Follow annotated tags from ``oid`` to the commit they name.

        Args:
            oid: Id of a commit or of a chain of tags.

        Returns:
            The id of the commit. A commit is returned unchanged.

        Raises:
            ObjectNotFound: If an object along the chain does not exist.
            GitFormatError: If the chain holds more than 10 tags, or it ends at
                a tree or blob.
        """
        current = oid
        tags_seen = 0
        while True:
            obj = self.read(current)
            if obj.kind == "commit":
                return current
            if obj.kind != "tag":
                raise GitFormatError(f"object {oid} does not peel to a commit", oid=oid)
            if tags_seen == _MAX_PEEL_TAGS:
                raise GitFormatError(f"tag chain of {oid} is longer than {_MAX_PEEL_TAGS}", oid=oid)
            tags_seen += 1
            current = parse_tag(obj.body).object

    def iter_all_oids(self) -> Iterator[Oid]:
        """Yield the id of every object in the packs and the loose store, once each.

        Packed objects are yielded first, in index order, followed by loose
        objects that are not already yielded.

        Memory: the ids already yielded are kept in a set, so that an object
        stored both packed and loose is reported once. The set grows with the
        number of objects and is not capped by :class:`Limits`; this cost is
        accepted in DESIGN.md (section 3.8) as the price of exact deduplication.
        """
        seen: set[Oid] = set()
        packed = (oid for index, _ in self._load_packs() for oid, _ in index.offsets())
        for oid in itertools.chain(packed, self._loose_oids()):
            if oid not in seen:
                seen.add(oid)
                yield oid

    def _expect(self, oid: Oid, kind: ObjectKind) -> bytes:
        """Return the body of an object that must have the given kind."""
        obj = self.read(oid)
        if obj.kind != kind:
            raise GitFormatError(f"object {oid} is a {obj.kind}, not a {kind}", oid=oid)
        return obj.body

    def _read_stored(self, oid: Oid, budget: DeltaBudget) -> RawObject:
        """Read an object from the first pack that lists it, or from the loose store."""
        for index, pack in self._load_packs():
            if index.lookup(oid) is not None:
                return pack.read(oid, budget=budget)
        loose = self._contained(self._git_dir / "objects" / oid[:2] / oid[2:])
        return read_loose(loose, oid, self._limits)

    def _contained(self, path: Path) -> Path:
        """Resolve ``path`` and require the result to lie inside the git directory.

        The path may name a file that does not exist yet; the caller decides
        what a missing file means.

        Returns:
            The resolved path, which the caller should open instead of ``path``.

        Raises:
            GitFormatError: If the path cannot be resolved or resolves outside
                the git directory.
        """
        try:
            real = path.resolve()
            root = self._git_dir.resolve()
        except (OSError, RuntimeError) as exc:
            raise GitFormatError(f"cannot resolve {path.name}") from exc
        if not real.is_relative_to(root):
            raise GitFormatError(f"{path.name} resolves outside the git directory")
        return real

    def _resolve_base(self, oid: Oid, budget: DeltaBudget) -> RawObject:
        """Resolve a ``REF_DELTA`` base that a pack does not hold.

        Each nested call counts one hop of the cross-pack chain. More than
        ``limits.max_delta_depth`` hops are rejected, which also stops cycles
        that pass through several packs. The hop shares ``budget`` with the
        read that requested it.

        Raises:
            GitFormatError: If the chain of cross-pack hops is too long.
            ObjectNotFound: If the base is in no pack and not loose.
        """
        if self._base_depth >= self._limits.max_delta_depth:
            raise GitFormatError(
                f"cross-pack delta chain is longer than {self._limits.max_delta_depth} deltas",
                oid=oid,
            )
        self._base_depth += 1
        try:
            return self._read(oid, budget)
        finally:
            self._base_depth -= 1

    def _load_packs(self) -> list[tuple[PackIndex, Pack]]:
        """Open the packs of the repository on first use."""
        if self._packs is None:
            self._packs = self._open_packs()
        return self._packs

    def _open_packs(self) -> list[tuple[PackIndex, Pack]]:
        """Open every ``objects/pack/*.idx`` file together with its ``.pack`` file.

        The pack directory is resolved inside the git directory and listed
        lazily. Every file is sized on an open descriptor before any of them is
        read: the summed index sizes are checked against
        ``limits.max_total_index_bytes`` and the summed pack sizes against
        ``limits.max_total_pack_bytes``, so no pack is hashed once the budget is
        exceeded.

        Raises:
            GitFormatError: If there are more than ``limits.max_packs`` indexes,
                the indexes together exceed ``limits.max_total_index_bytes``, the
                packs together exceed ``limits.max_total_pack_bytes``, or an
                index or pack is missing, oversized, unreadable or invalid.
        """
        pack_dir = self._contained(self._git_dir / "objects" / "pack")
        files: list[tuple[Path, Path]] = []
        total_index_bytes = 0
        total_pack_bytes = 0
        for idx_path in _list_pack_indexes(pack_dir, self._limits.max_packs):
            idx_file = self._contained(idx_path)
            pack_file = self._contained(idx_path.with_suffix(".pack"))
            total_index_bytes += _regular_size(idx_file)
            if total_index_bytes > self._limits.max_total_index_bytes:
                raise GitFormatError(
                    f"index files exceed {self._limits.max_total_index_bytes} bytes in total"
                )
            total_pack_bytes += _regular_size(pack_file)
            if total_pack_bytes > self._limits.max_total_pack_bytes:
                raise GitFormatError(
                    f"packs exceed {self._limits.max_total_pack_bytes} bytes in total"
                )
            files.append((idx_file, pack_file))
        return [self._open_pack(idx_file, pack_file) for idx_file, pack_file in files]

    def _open_pack(self, idx_file: Path, pack_file: Path) -> tuple[PackIndex, Pack]:
        """Parse one index and open the pack it describes.

        Both paths must already be resolved inside the git directory and be
        regular files.
        """
        index = PackIndex.parse(_read_capped(idx_file, _MAX_INDEX_BYTES))
        return index, Pack.open(pack_file, index, self._limits, self._resolve_base)

    def _loose_oids(self) -> Iterator[Oid]:
        """Yield the ids named by the files of ``objects/xx/``.

        Raises:
            GitFormatError: If the store cannot be inspected, or the walk visits
                more than ``_MAX_LOOSE_ENTRIES`` entries.
        """
        objects = self._git_dir / "objects"
        if not _is_dir(objects):
            return
        top = _list_dir(objects, _MAX_LOOSE_ENTRIES)
        visited = len(top)
        for fan_out in top:
            if len(fan_out.name) != 2 or not _is_dir(fan_out):
                continue
            listing = _list_dir(fan_out, _MAX_LOOSE_ENTRIES - visited)
            visited += len(listing)
            for entry in listing:
                oid = fan_out.name + entry.name
                if is_oid(oid):
                    yield oid


def _read_capped(path: Path, limit: int) -> bytes:
    """Read a regular file of at most ``limit`` bytes from a single open.

    Reading ``limit + 1`` bytes from the same descriptor that the type is
    checked on means the bytes checked are the bytes returned, even if the file
    changes.

    Raises:
        GitFormatError: If the file cannot be read, is not a regular file, or is
            larger than ``limit``.
    """
    try:
        data = read_regular(path, limit)
    except NotRegularFileError as exc:
        raise GitFormatError(f"{path.name} is not a regular file") from exc
    except OSError as exc:
        raise GitFormatError(f"cannot read {path.name}") from exc
    if len(data) > limit:
        raise GitFormatError(f"{path.name} is larger than {limit} bytes")
    return data


def _regular_size(path: Path) -> int:
    """Return the size of a regular file, measured on an open descriptor.

    Raises:
        GitFormatError: If the file cannot be read or is not a regular file.
    """
    try:
        return regular_size(path)
    except NotRegularFileError as exc:
        raise GitFormatError(f"{path.name} is not a regular file") from exc
    except OSError as exc:
        raise GitFormatError(f"cannot read {path.name}") from exc


def _list_pack_indexes(pack_dir: Path, max_packs: int) -> list[Path]:
    """Return the ``.idx`` files of a pack directory in name order.

    Entries are read lazily and the listing stops once ``max_packs + 1`` indexes
    have been seen, so a directory with too many packs is refused without
    listing all of it. Other entries are not counted, because a pack normally
    sits beside its ``.pack`` file and optional companions.

    Raises:
        GitFormatError: If the directory cannot be listed or holds more than
            ``max_packs`` indexes.
    """
    if not _is_dir(pack_dir):
        return []
    found: list[Path] = []
    try:
        with os.scandir(pack_dir) as iterator:
            for entry in iterator:
                if not entry.name.endswith(".idx") or not entry.is_file():
                    continue
                found.append(pack_dir / entry.name)
                if len(found) > max_packs:
                    break
    except OSError as exc:
        raise GitFormatError("cannot list the pack directory") from exc
    if len(found) > max_packs:
        raise GitFormatError(f"repository has more than {max_packs} packs")
    return sorted(found)


def _list_dir(path: Path, max_entries: int) -> list[Path]:
    """Return the entries of a directory in name order.

    At most ``max_entries + 1`` entries are read, so a directory with more
    entries is refused without listing all of them.

    Raises:
        GitFormatError: If the directory cannot be listed or holds more than
            ``max_entries`` entries.
    """
    try:
        with os.scandir(path) as iterator:
            entries = [Path(entry.path) for entry in itertools.islice(iterator, max_entries + 1)]
    except OSError as exc:
        raise GitFormatError(f"cannot list {path.name}") from exc
    if len(entries) > max_entries:
        raise GitFormatError(f"{path.name} holds more than {max_entries} entries")
    return sorted(entries)


def _is_dir(path: Path) -> bool:
    """Return whether ``path`` is a directory.

    Raises:
        GitFormatError: If the path cannot be inspected.
    """
    try:
        return path.is_dir()
    except OSError as exc:
        raise GitFormatError(f"cannot inspect {path.name}") from exc
