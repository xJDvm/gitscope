"""Object store of a git repository: loose objects, packfiles and a bounded cache.

``Repository.open`` accepts a work tree (``path/.git``) or a bare repository.
Packs are opened on first use from ``objects/pack/*.idx`` and their matching
``.pack`` files. Objects are looked up in the packs first and then among the
loose objects. A ``REF_DELTA`` whose base lives in another pack is resolved
through the repository, and the number of such hops is bounded by
``limits.max_delta_depth``.
"""

import itertools
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from gitscope.errors import GitFormatError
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
from gitscope.pack import Pack
from gitscope.refs import Refs, read_refs

_DEFAULT_LIMITS: Final = Limits()
_MAX_PEEL_TAGS: Final = 10
_MAX_INDEX_BYTES: Final = 256 * MIB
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
        # Number of cross-pack base resolutions currently on the stack.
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
                supported), or if ``path`` is neither a work tree nor a bare
                repository.
        """
        dot_git = path / ".git"
        if dot_git.is_file():
            raise GitFormatError(".git files (gitdir pointers) are not supported")
        if dot_git.is_dir():
            return cls(dot_git, limits)
        if (path / "HEAD").is_file() and (path / "objects").is_dir():
            return cls(path, limits)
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
        if not is_oid(oid):
            raise GitFormatError(f"not an object id: {oid!r}")
        cached = self._cache.get(oid)
        if cached is not None:
            return cached
        obj = self._read_stored(oid)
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

    def _read_stored(self, oid: Oid) -> RawObject:
        """Read an object from the first pack that lists it, or from the loose store."""
        for index, pack in self._load_packs():
            if index.lookup(oid) is not None:
                return pack.read(oid)
        loose = self._git_dir / "objects" / oid[:2] / oid[2:]
        return read_loose(loose, oid, self._limits)

    def _resolve_base(self, oid: Oid) -> RawObject:
        """Resolve a ``REF_DELTA`` base that a pack does not hold.

        Each nested call counts one hop of the cross-pack chain. More than
        ``limits.max_delta_depth`` hops are rejected, which also stops cycles
        that pass through several packs.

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
            return self.read(oid)
        finally:
            self._base_depth -= 1

    def _load_packs(self) -> list[tuple[PackIndex, Pack]]:
        """Open the packs of the repository on first use."""
        if self._packs is None:
            self._packs = self._open_packs()
        return self._packs

    def _open_packs(self) -> list[tuple[PackIndex, Pack]]:
        """Open every ``objects/pack/*.idx`` file together with its ``.pack`` file.

        Raises:
            GitFormatError: If there are more than ``limits.max_packs`` indexes,
                or an index or pack is missing, oversized, unreadable or invalid.
        """
        pack_dir = self._git_dir / "objects" / "pack"
        index_paths = sorted(path for path in pack_dir.glob("*.idx") if path.is_file())
        if len(index_paths) > self._limits.max_packs:
            raise GitFormatError(f"repository has more than {self._limits.max_packs} packs")
        return [self._open_pack(path) for path in index_paths]

    def _open_pack(self, idx_path: Path) -> tuple[PackIndex, Pack]:
        """Parse one index and open the pack it describes."""
        try:
            if idx_path.stat().st_size > _MAX_INDEX_BYTES:
                raise GitFormatError(f"{idx_path.name} is larger than {_MAX_INDEX_BYTES} bytes")
            index = PackIndex.parse(idx_path.read_bytes())
        except OSError as exc:
            raise GitFormatError(f"cannot read {idx_path.name}") from exc
        try:
            pack = Pack.open(idx_path.with_suffix(".pack"), index, self._limits, self._resolve_base)
        except OSError as exc:
            raise GitFormatError(f"cannot open the pack of {idx_path.name}") from exc
        return index, pack

    def _loose_oids(self) -> Iterator[Oid]:
        """Yield the ids named by the files of ``objects/xx/``."""
        objects = self._git_dir / "objects"
        if not objects.is_dir():
            return
        for fan_out in sorted(objects.iterdir()):
            if len(fan_out.name) != 2 or not fan_out.is_dir():
                continue
            for entry in sorted(fan_out.iterdir()):
                oid = fan_out.name + entry.name
                if is_oid(oid):
                    yield oid
