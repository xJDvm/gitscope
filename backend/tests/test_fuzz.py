"""Fuzz tests: damaged packs, indexes, loose objects and deltas fail cleanly.

A real repository is packed by the git CLI, with deltas, and gets one loose
object. Hypothesis then damages one of its files with a bit flip, a truncation
or an insertion, and sometimes reseals the trailing SHA-1 so that the damage
reaches the parser instead of being caught by the checksum. Every object id is
then read. Each read must return an object whose content hashes to its id, or
raise :class:`GitFormatError`. Any other exception is a bug.
"""

import hashlib
import shutil
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from gitcli import git_executable, run_git
from hypothesis import given, settings
from hypothesis import strategies as st
from packgen import seal

from gitscope.errors import GitFormatError
from gitscope.idx import PackIndex
from gitscope.objects import Oid, oid_of
from gitscope.repo import Repository

pytestmark = pytest.mark.skipif(git_executable() is None, reason="git is not installed")

FUZZ: Final = settings(max_examples=100, deadline=None)
"""Settings shared by the fuzz tests; each test draws at most 100 damaged copies."""
_SHA_LEN: Final = 20
_OFS_DELTA: Final = 6
_REF_DELTA: Final = 7
_VERSIONS: Final = 8
_REPACK_ARGS: Final = ["repack", "-adf", "--depth=50", "--window=250"]
_SHARED_LINES: Final = tuple(f"shared line {number}\n".encode() for number in range(60))
_LOOSE_CONTENT: Final = b"loose blob\n"


@dataclass(frozen=True)
class Fixture:
    """A packed repository together with the files that the fuzz tests damage.

    Attributes:
        root: Work tree of the repository; its ``.git`` directory is copied
            before each damaged read.
        oids: Every object id that git lists for the repository.
        pack: Pack path relative to ``.git``.
        index: Index path relative to ``.git``.
        loose: Loose object path relative to ``.git``.
        delta: Byte range ``[start, end)`` of one delta entry inside the pack.
    """

    root: Path
    oids: tuple[Oid, ...]
    pack: str
    index: str
    loose: str
    delta: tuple[int, int]


@pytest.fixture(scope="session")
def fixture(tmp_path_factory: pytest.TempPathFactory) -> Fixture:
    """Build the packed source repository once for the whole session."""
    home = tmp_path_factory.mktemp("home")
    return _build_fixture(tmp_path_factory.mktemp("source"), home)


def _build_fixture(parent: Path, home: Path) -> Fixture:
    """Create a repository under ``parent``, repack it with deltas and add a loose object."""
    root = parent / "work"
    root.mkdir()
    run_git(root, ["init", "-q"], home=home)
    lines = list(_SHARED_LINES)
    for version in range(_VERSIONS):
        lines[version] = f"changed in version {version}\n".encode()
        _write(root / "src" / "app.py", b"".join(lines))
        _write(root / "data.bin", bytes(range(256)) * (version + 1))
        run_git(root, ["add", "-A"], home=home)
        run_git(root, ["commit", "-q", "-m", f"version {version}"], home=home)
    run_git(root, _REPACK_ARGS, home=home)
    loose_oid = (
        run_git(root, ["hash-object", "-w", "--stdin"], home=home, stdin=_LOOSE_CONTENT)
        .decode("ascii")
        .strip()
    )
    oids = tuple(
        run_git(
            root,
            ["cat-file", "--batch-all-objects", "--batch-check=%(objectname)"],
            home=home,
        )
        .decode("ascii")
        .split()
    )
    git_dir = root / ".git"
    pack = _single_pack(git_dir / "objects" / "pack")
    index = pack.with_suffix(".idx")
    pack_bytes = pack.read_bytes()
    return Fixture(
        root=root,
        oids=oids,
        pack=pack.relative_to(git_dir).as_posix(),
        index=index.relative_to(git_dir).as_posix(),
        loose=f"objects/{loose_oid[:2]}/{loose_oid[2:]}",
        delta=_delta_range(pack_bytes, PackIndex.parse(index.read_bytes())),
    )


def _write(path: Path, content: bytes) -> None:
    """Write a file, creating its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _single_pack(pack_dir: Path) -> Path:
    """Return the only ``.pack`` file in ``pack_dir``, which a full repack leaves behind."""
    packs = sorted(pack_dir.glob("*.pack"))
    if len(packs) != 1:
        raise AssertionError(f"expected one pack, found {len(packs)}")
    return packs[0]


def _delta_range(pack: bytes, index: PackIndex) -> tuple[int, int]:
    """Return the byte range of the first delta entry, from its offset to the next entry.

    The type of an entry is held in bits 4 to 6 of its first byte.
    """
    starts = sorted(offset for _, offset in index.offsets())
    ends = starts[1:] + [len(pack) - _SHA_LEN]
    for start, end in zip(starts, ends, strict=True):
        if (pack[start] >> 4) & 0b111 in (_OFS_DELTA, _REF_DELTA):
            return start, end
    raise AssertionError("the fixture repository has no delta entry")


def _flip(blob: bytes, position: int, bit: int) -> bytes:
    """Return ``blob`` with one bit inverted."""
    return blob[:position] + bytes([blob[position] ^ (1 << bit)]) + blob[position + 1 :]


def _insert(blob: bytes, position: int, extra: bytes) -> bytes:
    """Return ``blob`` with ``extra`` inserted before ``position``."""
    return blob[:position] + extra + blob[position:]


def _damage(blob: bytes, lo: int, hi: int) -> st.SearchStrategy[bytes]:
    """Return a strategy of damaged copies of ``blob`` whose edits lie inside ``[lo, hi)``.

    Each copy has one bit flipped, or is truncated, or has 1 to 16 random bytes
    inserted. Truncation keeps at least ``lo`` bytes, so the cut falls in the region.
    """
    flips = st.tuples(st.integers(lo, hi - 1), st.integers(0, 7)).map(
        lambda edit: _flip(blob, edit[0], edit[1])
    )
    truncations = st.integers(lo, hi - 1).map(lambda cut: blob[:cut])
    insertions = st.tuples(st.integers(lo, hi), st.binary(min_size=1, max_size=16)).map(
        lambda edit: _insert(blob, edit[0], edit[1])
    )
    return st.one_of(flips, truncations, insertions)


def _resealed(blob: bytes) -> bytes:
    """Replace the trailing SHA-1 of a pack or index with the digest of the rest."""
    return seal(blob[:-_SHA_LEN])


def _index_for(index: bytes, pack: bytes) -> bytes:
    """Rewrite the pack checksum recorded in an index, and reseal the index.

    A version 2 index ends with the pack checksum followed by its own checksum.
    """
    return seal(index[: -2 * _SHA_LEN] + pack[-_SHA_LEN:])


def _read(fixture: Fixture, relative: str) -> bytes:
    """Return the bytes of a file of the source repository."""
    return (fixture.root / ".git" / relative).read_bytes()


def _tree_digest(root: Path) -> bytes:
    """Return a SHA-256 digest over the relative paths and contents of the files under ``root``."""
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        name = path.relative_to(root).as_posix().encode()
        digest.update(name + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.digest()


def _copy_writable(src: Path, dst: Path) -> None:
    """Copy the ``.git`` directory ``src`` to ``dst`` so that every copied entry is writable.

    Git creates pack, index and object files read-only, and ``copytree`` keeps those
    modes, so owner write permission is added to every copied file and directory.
    """
    shutil.copytree(src, dst)
    for path in (dst, *dst.rglob("*")):
        path.chmod(path.stat().st_mode | stat.S_IWUSR)


def _read_every_object(fixture: Fixture, root: Path) -> None:
    """Open the repository under ``root`` and read every object id of the fixture.

    Raises:
        AssertionError: If a read returns content that does not hash to its id.
        Exception: Any exception that is not a :class:`GitFormatError` propagates.
    """
    try:
        repo = Repository.open(root)
    except GitFormatError:
        return
    for oid in fixture.oids:
        try:
            obj = repo.read(oid)
        except GitFormatError:
            continue
        assert obj.oid == oid
        assert oid_of(obj.kind, obj.body) == oid


def _check_reads(fixture: Fixture, files: Mapping[str, bytes]) -> None:
    """Copy the repository, overwrite ``files`` in the copy, and read every object id.

    The damage is written only to the copy. The ``.git`` directory of the fixture
    must be byte-for-byte unchanged afterwards.

    Raises:
        AssertionError: If a read returns content that does not hash to its id, or
            if the fixture was modified.
        Exception: Any exception that is not a :class:`GitFormatError` propagates.
    """
    source = fixture.root / ".git"
    before = _tree_digest(source)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        _copy_writable(source, root / ".git")
        for relative, content in files.items():
            (root / ".git" / relative).write_bytes(content)
        _read_every_object(fixture, root)
    assert _tree_digest(source) == before, "the fixture repository was modified"


def test_undamaged_fixture_reads_every_object(fixture: Fixture) -> None:
    """The unmodified repository reads back every object, so damage is the only cause of errors."""
    assert (fixture.root / ".git" / fixture.loose).is_file()
    repo = Repository.open(fixture.root)
    for oid in fixture.oids:
        obj = repo.read(oid)
        assert obj.oid == oid
        assert oid_of(obj.kind, obj.body) == oid


@FUZZ
@given(data=st.data())
def test_damaged_pack_reads_soundly(fixture: Fixture, data: st.DataObject) -> None:
    """A damaged pack is rejected by its checksum, or parsed and read soundly once resealed."""
    pack = _read(fixture, fixture.pack)
    index = _read(fixture, fixture.index)
    damaged = data.draw(_damage(pack, 0, len(pack)))
    if data.draw(st.booleans()):
        sealed = _resealed(damaged)
        files = {fixture.pack: sealed, fixture.index: _index_for(index, sealed)}
    else:
        files = {fixture.pack: damaged}
    _check_reads(fixture, files)


@FUZZ
@given(data=st.data())
def test_damaged_index_reads_soundly(fixture: Fixture, data: st.DataObject) -> None:
    """A damaged index is rejected by its checksum, or parsed and read soundly once resealed."""
    index = _read(fixture, fixture.index)
    damaged = data.draw(_damage(index, 0, len(index)))
    if data.draw(st.booleans()):
        damaged = _resealed(damaged)
    _check_reads(fixture, {fixture.index: damaged})


@FUZZ
@given(data=st.data())
def test_damaged_loose_object_reads_soundly(fixture: Fixture, data: st.DataObject) -> None:
    """A damaged loose object is rejected, or read back only if it still hashes to its id."""
    loose = _read(fixture, fixture.loose)
    damaged = data.draw(_damage(loose, 0, len(loose)))
    _check_reads(fixture, {fixture.loose: damaged})


@FUZZ
@given(data=st.data())
def test_damaged_delta_entry_reads_soundly(fixture: Fixture, data: st.DataObject) -> None:
    """Damage confined to one delta entry, with the pack resealed so the delta is parsed.

    The pack and its index are always resealed here; otherwise the checksum
    would reject every damaged copy before the delta is looked at.
    """
    pack = _read(fixture, fixture.pack)
    index = _read(fixture, fixture.index)
    lo, hi = fixture.delta
    sealed = _resealed(data.draw(_damage(pack, lo, hi)))
    _check_reads(fixture, {fixture.pack: sealed, fixture.index: _index_for(index, sealed)})
