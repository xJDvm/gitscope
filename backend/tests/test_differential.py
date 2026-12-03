"""Differential tests: the object store and refs read by gitscope match the git CLI.

Random small histories are built with git itself and read back in three
states: loose objects, after ``git gc``, and after a deep ``git repack``. In
every state the type and bytes of each object, and the refs and HEAD, must be
the ones git reports.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest
from gitcli import git_executable, run_git
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.objects import Oid
from gitscope.repo import Repository

pytestmark = pytest.mark.skipif(git_executable() is None, reason="git is not installed")

PROPERTY = settings(max_examples=15, deadline=None)
BRANCHES: Final = ("main", "feature", "topic")
PATHS: Final = (
    "README",
    "src/app.py",
    "src/lib/util.py",
    "docs/a/b/notes.txt",
    "bin/data.bin",
    "empty.txt",
)
# Lines shared by many versions, so that repacking produces real deltas.
LINES: Final = (b"alpha\n", b"beta\n", b"gamma\n", b"\n", b"# note\n")
_BASE_TIME: Final = 1_700_000_000
_REPACK_ARGS: Final = ["repack", "-adf", "--depth=50", "--window=250"]


@dataclass(frozen=True)
class Commit:
    """A commit on a branch that writes some paths and removes others.

    Attributes:
        branch: Index into ``BRANCHES``. The first commit always lands on main.
        writes: ``(path, content)`` pairs written before committing.
        removes: Paths deleted before committing, if they exist.
    """

    branch: int
    writes: tuple[tuple[str, bytes], ...]
    removes: tuple[str, ...]


@dataclass(frozen=True)
class Merge:
    """A commit on another branch, then a ``--no-ff`` merge of that branch.

    Attributes:
        branch: Index into ``BRANCHES`` of the branch to merge. The step is
            skipped when that branch has no commits yet or is the current one.
        writes: ``(path, content)`` pairs committed on that branch before the
            merge, so that the merge always has a second parent to record.
    """

    branch: int
    writes: tuple[tuple[str, bytes], ...]


@dataclass(frozen=True)
class History:
    """A complete repository plan.

    Attributes:
        steps: Commits and merges in order; the first step is always a commit.
        tag_after: Index of the step after which an annotated tag is created on
            HEAD, or ``None`` for no tag.
        detach: Whether HEAD is left detached at its commit.
    """

    steps: tuple[Commit | Merge, ...]
    tag_after: int | None
    detach: bool


_content = st.one_of(
    st.just(b""),
    st.binary(max_size=200),
    st.lists(st.sampled_from(LINES), max_size=40).map(b"".join),
)
_branch = st.integers(min_value=0, max_value=len(BRANCHES) - 1)
_writes = st.lists(st.tuples(st.sampled_from(PATHS), _content), max_size=3).map(tuple)
_commit = st.builds(
    Commit,
    branch=_branch,
    writes=_writes,
    removes=st.lists(st.sampled_from(PATHS), max_size=1).map(tuple),
)
_merge = st.builds(Merge, branch=_branch, writes=_writes)


@st.composite
def histories(draw: st.DrawFn) -> History:
    """Draw a history of at most 15 steps with branches, merges and an optional tag."""
    steps: list[Commit | Merge] = [draw(_commit)]
    steps += draw(st.lists(st.one_of(_commit, _merge, _merge), max_size=14))
    tag_after = draw(st.one_of(st.none(), st.integers(min_value=0, max_value=len(steps) - 1)))
    return History(steps=tuple(steps), tag_after=tag_after, detach=draw(st.booleans()))


def build_history(root: Path, history: History) -> tuple[Path, Path]:
    """Create a repository under ``root`` with the commits of ``history``.

    Returns:
        The work tree and the home directory used for every git call.
    """
    work = root / "work"
    home = root / "home"
    work.mkdir(parents=True)
    home.mkdir()
    run_git(work, ["init", "-q"], home=home)
    born: set[str] = set()
    current = BRANCHES[0]
    for index, step in enumerate(history.steps):
        date = f"{_BASE_TIME + index * 60} +0000"
        if isinstance(step, Commit):
            name = BRANCHES[step.branch] if born else BRANCHES[0]
            if name != current:
                run_git(work, _switch_args(name, create=name not in born), home=home)
                current = name
            _commit_all(work, home, step.writes, step.removes, f"step {index}", date)
            born.add(name)
        else:
            source = BRANCHES[step.branch]
            if source in born and source != current:
                run_git(work, ["switch", "-q", source], home=home)
                _commit_all(work, home, step.writes, (), f"side {index}", date)
                run_git(work, ["switch", "-q", current], home=home)
                # "ours" keeps the merge conflict-free while both parents are recorded.
                run_git(
                    work,
                    ["merge", "-q", "--no-ff", "-s", "ours", "-m", f"merge {source}", source],
                    home=home,
                    date=date,
                )
        if history.tag_after == index:
            run_git(work, ["tag", "-a", "-m", "release", "v1"], home=home, date=date)
    if history.detach:
        run_git(work, ["checkout", "-q", "--detach"], home=home)
    return work, home


def _commit_all(
    work: Path,
    home: Path,
    writes: tuple[tuple[str, bytes], ...],
    removes: tuple[str, ...],
    message: str,
    date: str,
) -> None:
    """Apply file changes to the work tree and commit them, even when nothing changed."""
    for path, content in writes:
        _write(work / path, content)
    for path in removes:
        _remove(work / path)
    run_git(work, ["add", "-A"], home=home)
    run_git(work, ["commit", "-q", "--allow-empty", "-m", message], home=home, date=date)


def _switch_args(name: str, *, create: bool) -> list[str]:
    """Return the ``git switch`` arguments that move to ``name``, creating it if asked."""
    if create:
        return ["switch", "-q", "-c", name]
    return ["switch", "-q", name]


def _write(path: Path, content: bytes) -> None:
    """Write a file, creating its parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _remove(path: Path) -> None:
    """Delete a file if it exists."""
    if path.is_file():
        path.unlink()


def _git_objects(work: Path, home: Path) -> dict[Oid, tuple[str, bytes]]:
    """Return ``{oid: (type, body)}`` for every object git can list in ``work``."""
    listing = run_git(
        work,
        ["cat-file", "--batch-all-objects", "--batch-check=%(objectname)"],
        home=home,
    ).decode("ascii")
    oids = listing.split()
    assert len(oids) == len(set(oids))
    data = run_git(
        work,
        ["cat-file", "--batch"],
        home=home,
        stdin="".join(f"{oid}\n" for oid in oids).encode("ascii"),
    )
    objects: dict[Oid, tuple[str, bytes]] = {}
    position = 0
    for oid in oids:
        header_end = data.index(b"\n", position)
        name, kind, size_text = data[position:header_end].split(b" ")
        assert name.decode("ascii") == oid
        body_start = header_end + 1
        body_end = body_start + int(size_text)
        objects[oid] = (kind.decode("ascii"), data[body_start:body_end])
        position = body_end + 1
    assert position == len(data)
    return objects


def _check_refs(work: Path, home: Path, repo: Repository, *, packed: bool) -> None:
    """Assert that the refs, HEAD and tag peels read by ``repo`` match git."""
    expected_refs: dict[str, Oid] = {}
    expected_peeled: dict[str, Oid] = {}
    listing = run_git(
        work,
        ["for-each-ref", "--format=%(objectname) %(refname) %(*objectname)"],
        home=home,
    ).decode("ascii")
    for line in listing.splitlines():
        oid, name, peeled = (line.split(" ") + [""])[:3]
        expected_refs[name] = oid
        if peeled:
            expected_peeled[name] = peeled

    head = run_git(work, ["rev-parse", "HEAD"], home=home).decode("ascii").strip()
    symbolic = run_git(work, ["rev-parse", "--symbolic-full-name", "HEAD"], home=home)
    head_target = symbolic.decode("ascii").strip()

    refs = repo.refs()
    assert refs.refs == expected_refs
    assert refs.head == head
    assert refs.head_target == (None if head_target == "HEAD" else head_target)
    if packed:
        # Peel lines exist only in packed-refs, which the loose state does not have.
        assert refs.peeled == expected_peeled
    for name, oid in refs.refs.items():
        if name.startswith("refs/tags/"):
            commit = run_git(work, ["rev-parse", f"{name}^{{commit}}"], home=home)
            assert repo.peel(oid) == commit.decode("ascii").strip()


def check_against_git(work: Path, home: Path, *, packed: bool) -> None:
    """Assert that gitscope reads the objects, refs and HEAD of ``work`` as git does."""
    expected = _git_objects(work, home)
    repo = Repository.open(work)

    listed = list(repo.iter_all_oids())
    assert len(listed) == len(set(listed))
    assert set(listed) == set(expected)
    for oid, (kind, body) in expected.items():
        obj = repo.read(oid)
        assert (obj.kind, obj.body) == (kind, body), oid
    _check_refs(work, home, Repository.open(work), packed=packed)


@PROPERTY
@given(history=histories())
def test_object_store_and_refs_match_git(
    tmp_path_factory: pytest.TempPathFactory, history: History
) -> None:
    root = tmp_path_factory.mktemp("differential")
    work, home = build_history(root, history)

    check_against_git(work, home, packed=False)

    run_git(work, ["gc", "-q"], home=home)
    check_against_git(work, home, packed=True)

    run_git(work, _REPACK_ARGS, home=home)
    check_against_git(work, home, packed=True)


def test_repacked_history_contains_deltas(tmp_path_factory: pytest.TempPathFactory) -> None:
    """A fixed history of similar versions must yield deltas that gitscope resolves."""
    lines = [f"line {number}\n".encode() for number in range(200)]
    steps: list[Commit | Merge] = []
    for version in range(12):
        steps.append(Commit(0, (("src/app.py", b"".join(lines)),), ()))
        lines[version] = b"changed\n"
    history = History(steps=tuple(steps), tag_after=None, detach=False)
    root = tmp_path_factory.mktemp("deltas")
    work, home = build_history(root, history)

    run_git(work, _REPACK_ARGS, home=home)
    indexes = sorted((work / ".git" / "objects" / "pack").glob("*.idx"))
    assert len(indexes) == 1
    verified = run_git(work, ["verify-pack", "-v", str(indexes[0])], home=home).decode("ascii")
    # Delta entries carry two extra fields: the depth and the base object id.
    deltas = [line for line in verified.splitlines() if len(line.split()) == 7]
    assert len(deltas) >= 5

    check_against_git(work, home, packed=True)


def test_same_history_gives_same_ids_in_separate_repositories(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """The fixed git environment makes object ids depend only on the history."""
    history = History(
        steps=(Commit(0, (("README", b"hello\n"), ("bin/data.bin", b"\0\1")), ()),),
        tag_after=0,
        detach=False,
    )
    heads = []
    for label in ("first", "second"):
        work, home = build_history(tmp_path_factory.mktemp(label), history)
        heads.append(run_git(work, ["rev-parse", "HEAD"], home=home))
    assert heads[0] == heads[1]
