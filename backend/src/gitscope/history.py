"""Commit history: topological walk, changed paths and per-file churn.

``walk`` selects the commits reachable from a set of tips, newest first by
committer time, up to a limit, and orders them so that every commit precedes
its parents. ``changed_paths`` compares a commit's tree with the tree of its
first parent. ``churn`` aggregates those paths per file and per ISO week of
the author date, in UTC.
"""

import heapq
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from gitscope.errors import GitFormatError
from gitscope.objects import Commit, Oid, TreeEntry
from gitscope.repo import Repository

_TREE_MODE: Final = "40000"
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class FileChurn:
    """How often one path changed across a set of commits.

    Attributes:
        path: Slash-separated path relative to the repository root. Components that
            are not UTF-8 hold surrogate escapes, see :mod:`gitscope.objects`.
        changes: Number of commits that added, removed or changed the path.
        last_oid: Id of the first commit, in the order given to :func:`churn`,
            that changed the path.
        weeks: Number of changing commits per ISO week, keyed ``YYYY-Www`` and
            taken from the author date in UTC.
    """

    path: str
    changes: int
    last_oid: Oid
    weeks: dict[str, int]


@dataclass(frozen=True, slots=True)
class Churn:
    """The most changed files of a set of commits.

    Attributes:
        files: Files ordered by decreasing ``changes``, ties broken by path.
    """

    files: list[FileChurn]


def walk(repo: Repository, tips: Sequence[Oid], limit: int) -> list[Commit]:
    """List the commits reachable from ``tips`` in topological order.

    Commits are discovered through a max-heap on committer time, starting from
    the tips, and discovery stops once ``limit`` commits are known; tips beyond
    that point are ignored. The discovered commits are then ordered with Kahn's
    algorithm: a commit is emitted only after all of its discovered children, so
    every commit precedes its discovered parents. Among the commits that are
    ready, the newest committer time comes first, ties broken by the smaller id.

    The commit graph cannot contain cycles because each commit id is the hash of
    its content, so the ordering always emits every discovered commit.

    Args:
        repo: Repository to read the commits from.
        tips: Ids of the commits to start from, such as the tips of refs.
        limit: Largest number of commits to return; at least 1.

    Returns:
        The discovered commits, newest first. With no limit reached, this is the
        set of all commits reachable from ``tips``.

    Raises:
        ValueError: If ``limit`` is less than 1.
        GitFormatError: If a discovered commit is missing or malformed.
    """
    if limit < 1:
        raise ValueError(f"limit must be at least 1, not {limit}")
    commits: dict[Oid, Commit] = {}
    frontier: list[tuple[int, Oid]] = []

    def discover(oid: Oid) -> None:
        if oid in commits or len(commits) >= limit:
            return
        commit = repo.commit(oid)
        commits[oid] = commit
        heapq.heappush(frontier, _newest_first(commit))

    for tip in tips:
        discover(tip)
    while frontier:
        _, oid = heapq.heappop(frontier)
        for parent in commits[oid].parents:
            discover(parent)

    pending = dict.fromkeys(commits, 0)
    for commit in commits.values():
        for parent in commit.parents:
            if parent in commits:
                pending[parent] += 1
    ready = [_newest_first(commit) for commit in commits.values() if pending[commit.oid] == 0]
    heapq.heapify(ready)
    ordered: list[Commit] = []
    while ready:
        _, oid = heapq.heappop(ready)
        commit = commits[oid]
        ordered.append(commit)
        for parent in commit.parents:
            if parent in commits:
                pending[parent] -= 1
                if pending[parent] == 0:
                    heapq.heappush(ready, _newest_first(commits[parent]))
    return ordered


def changed_paths(repo: Repository, commit: Commit) -> list[str]:
    """List the paths that a commit adds, removes or changes.

    The tree of the commit is compared with the tree of its first parent, or
    with the empty tree for a root commit. Renames are not detected: a renamed
    file is one removed path and one added path. Subtrees whose ids are equal
    on both sides are skipped without being read.

    Args:
        repo: Repository holding the commit and its trees.
        commit: The commit to inspect.

    Returns:
        Slash-separated file paths, sorted. Symbolic links and submodules count
        as files. Components that are not UTF-8 hold surrogate escapes, so distinct
        byte names give distinct paths; encode with ``surrogateescape`` to get the
        original bytes back.

    Raises:
        GitFormatError: If a tree is malformed, has duplicate entry names, or
            is missing.
    """
    old_tree: Oid | None = repo.commit(commit.parents[0]).tree if commit.parents else None
    changed: list[str] = []
    # Pairs of tree ids still to compare, with the path prefix of their entries.
    pending: list[tuple[str, Oid | None, Oid | None]] = [("", old_tree, commit.tree)]
    while pending:
        prefix, old, new = pending.pop()
        if old == new:
            continue
        old_entries = _entries_by_name(repo, old)
        new_entries = _entries_by_name(repo, new)
        for name in old_entries.keys() | new_entries.keys():
            before = old_entries.get(name)
            after = new_entries.get(name)
            if before == after:
                continue
            path = prefix + name
            before_tree = _subtree(before)
            after_tree = _subtree(after)
            if before_tree is not None or after_tree is not None:
                pending.append((f"{path}/", before_tree, after_tree))
            if (before is not None and before_tree is None) or (
                after is not None and after_tree is None
            ):
                changed.append(path)
    return sorted(changed)


def churn(repo: Repository, commits: Sequence[Commit], top: int = 50) -> Churn:
    """Count how often each file changed across ``commits``.

    Every commit contributes at most once per path. The commits are expected
    newest first, as :func:`walk` returns them, so that ``last_oid`` is the most
    recent change.

    Args:
        repo: Repository holding the commits and their trees.
        commits: Commits to aggregate.
        top: Number of files to return; at least 1.

    Returns:
        The ``top`` most changed files.

    Raises:
        ValueError: If ``top`` is less than 1.
        GitFormatError: If a commit timestamp is out of the supported calendar
            range, or a commit's changed paths cannot be read.
    """
    if top < 1:
        raise ValueError(f"top must be at least 1, not {top}")
    changes: Counter[str] = Counter()
    last_oid: dict[str, Oid] = {}
    weeks: dict[str, Counter[str]] = {}
    for commit in commits:
        week = _iso_week(commit.author.timestamp)
        for path in changed_paths(repo, commit):
            changes[path] += 1
            last_oid.setdefault(path, commit.oid)
            weeks.setdefault(path, Counter())[week] += 1
    ranked = sorted(changes, key=lambda path: (-changes[path], path))[:top]
    return Churn(
        files=[
            FileChurn(
                path=path,
                changes=changes[path],
                last_oid=last_oid[path],
                weeks=dict(weeks[path]),
            )
            for path in ranked
        ]
    )


def _newest_first(commit: Commit) -> tuple[int, Oid]:
    """Return the heap key that orders commits newest first, then by id."""
    return -commit.committer.timestamp, commit.oid


def _entries_by_name(repo: Repository, tree: Oid | None) -> dict[str, TreeEntry]:
    """Return the entries of a tree keyed by name; an absent tree has none.

    Raises:
        GitFormatError: If two entries of the tree share a name.
    """
    if tree is None:
        return {}
    entries: dict[str, TreeEntry] = {}
    for entry in repo.tree(tree):
        if entry.name in entries:
            raise GitFormatError(f"tree {tree} has duplicate entry {entry.name!r}")
        entries[entry.name] = entry
    return entries


def _subtree(entry: TreeEntry | None) -> Oid | None:
    """Return the id of ``entry`` if it is a subtree, otherwise ``None``."""
    if entry is not None and entry.mode == _TREE_MODE:
        return entry.oid
    return None


def _iso_week(timestamp: int) -> str:
    """Return the ISO week ``YYYY-Www`` of a Unix timestamp, in UTC.

    Raises:
        GitFormatError: If the timestamp lies outside years 1 to 9999.
    """
    try:
        moment = _EPOCH + timedelta(seconds=timestamp)
    except OverflowError as exc:
        raise GitFormatError("commit timestamp is out of range") from exc
    year, week, _ = moment.isocalendar()
    return f"{year:04d}-W{week:02d}"
