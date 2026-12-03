"""Tests for the commit walk, changed paths and churn of ``gitscope.history``.

Synthetic repositories are written as loose objects directly, so the property
tests need no git binary and can control timestamps, clock skew and merges.
The differential tests build the same kind of history with ``git fast-import``
and compare the walk, the changed paths and the churn with the git CLI.
"""

import zlib
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from gitcli import git_executable, run_git
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.errors import GitFormatError, ObjectNotFound
from gitscope.history import changed_paths, churn, walk
from gitscope.limits import Limits
from gitscope.objects import Commit, ObjectKind, Oid, oid_of
from gitscope.repo import Repository

PROPERTY = settings(max_examples=60, deadline=None)
DIFFERENTIAL = settings(max_examples=15, deadline=None)
FILE_PATHS: Final = (
    "README",
    "src/app.py",
    "src/lib/util.py",
    "docs/notes.txt",
    "bin/data.bin",
    "src/z",
)
CONTENTS: Final = (b"", b"one\n", b"two\n", b"\0\x01\x02")
BASE_TIME: Final = 1_700_000_000
_IDENTITY: Final = "gitscope tests <tests@example.com>"


@dataclass(frozen=True)
class History:
    """A synthetic commit DAG with one file map per commit.

    Commit ``i`` has the parents ``parents[i]``, which are always smaller indices,
    so the list is in creation order. ``times`` holds the author and committer time
    of each commit and may contradict the DAG (clock skew). ``tips`` are the
    commits that carry a ref.

    Attributes:
        parents: Parent indices of each commit, in header order.
        times: Timestamp of each commit.
        files: File map (path to content) of each commit's tree.
        tips: Indices of the commits to start a walk from.
        limit: Walk limit used by the property tests.
    """

    parents: tuple[tuple[int, ...], ...]
    times: tuple[int, ...]
    files: tuple[Mapping[str, bytes], ...]
    tips: tuple[int, ...]
    limit: int


@st.composite
def histories(draw: st.DrawFn, max_commits: int = 15) -> History:
    """Draw a history of up to ``max_commits`` commits with merges and skew."""
    size = draw(st.integers(1, max_commits))
    parents: list[tuple[int, ...]] = []
    for index in range(size):
        if index == 0:
            parents.append(())
        else:
            drawn = draw(st.lists(st.integers(0, index - 1), max_size=2, unique=True))
            parents.append(tuple(drawn))
    times = tuple(draw(st.integers(BASE_TIME, BASE_TIME + 20)) for _ in range(size))
    files = tuple(draw(file_maps()) for _ in range(size))
    tips = tuple(draw(st.lists(st.integers(0, size - 1), min_size=1, unique=True)))
    limit = draw(st.integers(1, size + 2))
    return History(tuple(parents), times, files, tips, limit)


def file_maps() -> st.SearchStrategy[dict[str, bytes]]:
    """Draw a map from file path to content over the fixed, prefix-free path set."""
    return st.dictionaries(st.sampled_from(FILE_PATHS), st.sampled_from(CONTENTS))


def _init_bare(root: Path) -> Repository:
    """Create a bare layout (``HEAD`` and ``objects``) under ``root`` and open it."""
    (root / "objects").mkdir(parents=True, exist_ok=True)
    (root / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
    return Repository.open(root)


def _store(root: Path, kind: ObjectKind, body: bytes) -> Oid:
    """Write one loose object and return its id."""
    oid = oid_of(kind, body)
    path = root / "objects" / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(zlib.compress(f"{kind} {len(body)}\0".encode("ascii") + body))
    return oid


def _store_tree(root: Path, files: Mapping[str, bytes]) -> Oid:
    """Write the trees and blobs of a file map and return the root tree id."""
    entries: dict[str, tuple[str, Oid]] = {}
    subdirs: dict[str, dict[str, bytes]] = {}
    for path, content in files.items():
        head, _, rest = path.partition("/")
        if rest:
            subdirs.setdefault(head, {})[rest] = content
        else:
            entries[head] = ("100644", _store(root, "blob", content))
    for name, sub_files in subdirs.items():
        entries[name] = ("40000", _store_tree(root, sub_files))
    body = b"".join(
        f"{mode} {name}".encode() + b"\0" + bytes.fromhex(oid)
        for name, (mode, oid) in sorted(entries.items())
    )
    return _store(root, "tree", body)


def _commit_body(
    tree: Oid,
    parents: Sequence[Oid],
    author_time: int,
    committer_time: int,
    tz: str = "+0000",
) -> bytes:
    """Return the content of a commit object with the given parents and times."""
    lines = [f"tree {tree}", *(f"parent {parent}" for parent in parents)]
    lines.append(f"author {_IDENTITY} {author_time} {tz}")
    lines.append(f"committer {_IDENTITY} {committer_time} {tz}")
    return ("\n".join(lines) + "\n\nmessage\n").encode("utf-8")


def _commit(
    root: Path,
    files: Mapping[str, bytes],
    parents: Sequence[Oid] = (),
    *,
    author_time: int = BASE_TIME,
    committer_time: int = BASE_TIME,
    tz: str = "+0000",
) -> Oid:
    """Store a commit whose tree holds ``files`` and return its id."""
    tree = _store_tree(root, files)
    return _store(root, "commit", _commit_body(tree, parents, author_time, committer_time, tz))


def _store_history(root: Path, plan: History) -> tuple[Repository, list[Oid]]:
    """Write a synthetic history as loose objects and return its repository and ids."""
    repo = _init_bare(root)
    oids: list[Oid] = []
    for parents, when, files in zip(plan.parents, plan.times, plan.files, strict=True):
        oids.append(
            _commit(root, files, [oids[p] for p in parents], author_time=when, committer_time=when)
        )
    return repo, oids


def _reachable(plan: History, tips: Sequence[int]) -> set[int]:
    """Return the indices of the commits reachable from ``tips``, the tips included."""
    seen: set[int] = set()
    stack = list(tips)
    while stack:
        index = stack.pop()
        if index not in seen:
            seen.add(index)
            stack.extend(plan.parents[index])
    return seen


def _assert_topological(commits: Sequence[Commit]) -> None:
    """Assert that every commit precedes its parents that are in ``commits`` (H1)."""
    position = {commit.oid: index for index, commit in enumerate(commits)}
    assert len(position) == len(commits), "a commit appears twice"
    for commit in commits:
        for parent in commit.parents:
            if parent in position:
                assert position[parent] > position[commit.oid]


@PROPERTY
@given(histories())
def test_walk_is_topological_and_bounded(
    tmp_path_factory: pytest.TempPathFactory, plan: History
) -> None:
    root = tmp_path_factory.mktemp("walk")
    repo, oids = _store_history(root, plan)
    commits = walk(repo, [oids[i] for i in plan.tips], plan.limit)
    # Identical commits share an id, so the count is over distinct ids.
    reachable = {oids[i] for i in _reachable(plan, plan.tips)}
    # The walk stops at the limit or when every reachable commit is known.
    assert len(commits) == min(plan.limit, len(reachable))
    assert {commit.oid for commit in commits} <= reachable
    _assert_topological(commits)


@PROPERTY
@given(histories())
def test_walk_without_limit_returns_every_reachable_commit(
    tmp_path_factory: pytest.TempPathFactory, plan: History
) -> None:
    root = tmp_path_factory.mktemp("full")
    repo, oids = _store_history(root, plan)
    commits = walk(repo, [oids[i] for i in plan.tips], Limits().max_commits)
    assert {commit.oid for commit in commits} == {oids[i] for i in _reachable(plan, plan.tips)}
    for commit in commits:
        index = oids.index(commit.oid)
        assert commit.parents == tuple(oids[p] for p in plan.parents[index])


def test_walk_of_a_merge_puts_children_first_and_newest_parent_first(
    tmp_path: Path,
) -> None:
    repo = _init_bare(tmp_path)
    root = _commit(tmp_path, {"a": b"1"}, committer_time=1)
    left = _commit(tmp_path, {"a": b"2"}, [root], committer_time=2)
    right = _commit(tmp_path, {"a": b"3"}, [root], committer_time=3)
    merge = _commit(tmp_path, {"a": b"4"}, [left, right], committer_time=4)
    assert [c.oid for c in walk(repo, [merge], 10)] == [merge, right, left, root]


def test_walk_breaks_ties_by_oid(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    first = _commit(tmp_path, {"a": b"1"}, committer_time=5)
    second = _commit(tmp_path, {"a": b"2"}, committer_time=5)
    assert [c.oid for c in walk(repo, [first, second], 10)] == sorted([first, second])


def test_walk_limit_keeps_the_newest_chain(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    oid: Oid | None = None
    chain: list[Oid] = []
    for step in range(5):
        parents = () if oid is None else (oid,)
        oid = _commit(tmp_path, {"a": bytes([step])}, parents, committer_time=step)
        chain.append(oid)
    commits = walk(repo, [chain[-1]], 3)
    assert [c.oid for c in commits] == list(reversed(chain[-3:]))


@pytest.mark.parametrize("limit", [0, -1])
def test_walk_rejects_a_limit_below_one(tmp_path: Path, limit: int) -> None:
    repo = _init_bare(tmp_path)
    tip = _commit(tmp_path, {})
    with pytest.raises(ValueError):
        walk(repo, [tip], limit)


def test_walk_without_tips_is_empty(tmp_path: Path) -> None:
    assert walk(_init_bare(tmp_path), [], 10) == []


def test_walk_refuses_a_missing_parent(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    tip = _commit(tmp_path, {}, ["1" * 40])
    with pytest.raises(ObjectNotFound):
        walk(repo, [tip], 10)


def _commit_with_raw_tree(root: Path, tree_body: bytes) -> Oid:
    """Store a commit whose tree is the given raw body and return the commit id."""
    tree = _store(root, "tree", tree_body)
    return _store(root, "commit", _commit_body(tree, [], BASE_TIME, BASE_TIME))


def test_root_commit_lists_every_file_against_the_empty_tree(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    files = {"README": b"r", "src/app.py": b"a", "src/lib/util.py": b"u"}
    oid = _commit(tmp_path, files)
    assert changed_paths(repo, repo.commit(oid)) == sorted(files)


def test_commit_identical_to_its_parent_changes_nothing(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {"a/x": b"1", "b": b"2"})
    child = _commit(tmp_path, {"a/x": b"1", "b": b"2"}, [parent])
    assert changed_paths(repo, repo.commit(child)) == []


def test_modified_nested_file_is_the_only_change(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {"a/x": b"1", "a/y": b"1", "b": b"1"})
    child = _commit(tmp_path, {"a/x": b"2", "a/y": b"1", "b": b"1"}, [parent])
    assert changed_paths(repo, repo.commit(child)) == ["a/x"]


def test_added_and_removed_files_are_both_reported(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {"gone/z": b"1", "keep": b"1"})
    child = _commit(tmp_path, {"keep": b"1", "new/n": b""}, [parent])
    assert changed_paths(repo, repo.commit(child)) == ["gone/z", "new/n"]


def test_file_replaced_by_directory_reports_both_sides(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {"a": b"f"})
    child = _commit(tmp_path, {"a/x": b"g"}, [parent])
    assert changed_paths(repo, repo.commit(child)) == ["a", "a/x"]


def test_directory_replaced_by_file_reports_both_sides(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {"a/x": b"g"})
    child = _commit(tmp_path, {"a": b"f"}, [parent])
    assert changed_paths(repo, repo.commit(child)) == ["a", "a/x"]


def test_merge_is_compared_with_its_first_parent_only(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    first = _commit(tmp_path, {"a": b"1"})
    second = _commit(tmp_path, {"a": b"1", "b": b"1"})
    merge = _commit(tmp_path, {"a": b"1", "b": b"1"}, [first, second])
    assert changed_paths(repo, repo.commit(merge)) == ["b"]


def test_empty_file_counts_as_a_file(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    parent = _commit(tmp_path, {})
    child = _commit(tmp_path, {"e": b""}, [parent])
    assert changed_paths(repo, repo.commit(child)) == ["e"]


def test_deeply_nested_path_does_not_hit_the_recursion_limit(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    deep = "/".join(["d"] * 200) + "/f"
    oid = _commit(tmp_path, {deep: b"1"})
    assert changed_paths(repo, repo.commit(oid)) == [deep]


def test_duplicate_tree_entry_names_are_refused(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    blob = _store(tmp_path, "blob", b"x")
    entry = b"100644 a\0" + bytes.fromhex(blob)
    oid = _commit_with_raw_tree(tmp_path, entry + entry)
    with pytest.raises(GitFormatError, match="duplicate"):
        changed_paths(repo, repo.commit(oid))


def test_non_utf8_names_that_differ_stay_distinct_in_changed_paths(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    old = bytes.fromhex(_store(tmp_path, "blob", b"old"))
    new = bytes.fromhex(_store(tmp_path, "blob", b"new"))

    def commit(first: bytes, parents: list[Oid]) -> Oid:
        tree_body = b"100644 a\xff\0" + first + b"100644 a\xfe\0" + old
        tree = _store(tmp_path, "tree", tree_body)
        return _store(tmp_path, "commit", _commit_body(tree, parents, BASE_TIME, BASE_TIME))

    parent = commit(old, [])
    child = commit(new, [parent])

    assert changed_paths(repo, repo.commit(child)) == ["a\udcff"]
    assert changed_paths(repo, repo.commit(parent)) == ["a\udcfe", "a\udcff"]
    assert [file.path for file in churn(repo, [repo.commit(parent)]).files] == [
        "a\udcfe",
        "a\udcff",
    ]


@PROPERTY
@given(file_maps(), file_maps())
def test_changed_paths_equal_the_difference_of_the_file_maps(
    tmp_path_factory: pytest.TempPathFactory,
    before: dict[str, bytes],
    after: dict[str, bytes],
) -> None:
    root = tmp_path_factory.mktemp("pair")
    repo = _init_bare(root)
    first = _commit(root, before)
    second = _commit(root, after, [first])
    expected = sorted(path for path in FILE_PATHS if before.get(path) != after.get(path))
    assert changed_paths(repo, repo.commit(second)) == expected


@pytest.mark.parametrize(
    ("timestamp", "week"),
    [
        (int(datetime(2026, 12, 31, 12, tzinfo=UTC).timestamp()), "2026-W53"),
        (int(datetime(2027, 1, 1, 12, tzinfo=UTC).timestamp()), "2026-W53"),
        (int(datetime(2027, 1, 3, 23, 59, 59, tzinfo=UTC).timestamp()), "2026-W53"),
        (int(datetime(2027, 1, 4, 0, 0, tzinfo=UTC).timestamp()), "2027-W01"),
        (int(datetime(1970, 1, 1, tzinfo=UTC).timestamp()), "1970-W01"),
    ],
)
def test_churn_week_uses_the_iso_year_at_the_year_boundary(
    tmp_path: Path, timestamp: int, week: str
) -> None:
    repo = _init_bare(tmp_path)
    oid = _commit(tmp_path, {"a": b"1"}, author_time=timestamp)
    assert churn(repo, [repo.commit(oid)]).files[0].weeks == {week: 1}


def test_churn_week_is_taken_in_utc_not_in_the_written_offset(tmp_path: Path) -> None:
    # 2027-01-03 23:30 UTC is Monday 2027-01-04 00:30 in +0100, but ISO week 2026-W53 in UTC.
    instant = int(datetime(2027, 1, 3, 23, 30, tzinfo=UTC).timestamp())
    repo = _init_bare(tmp_path)
    oid = _commit(tmp_path, {"a": b"1"}, author_time=instant, tz="+0100")
    result = churn(repo, [repo.commit(oid)])
    assert result.files[0].weeks == {"2026-W53": 1}


def test_churn_week_comes_from_the_author_date_not_the_committer_date(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    author = int(datetime(2027, 1, 4, 12, tzinfo=UTC).timestamp())
    committer = int(datetime(2026, 12, 30, 12, tzinfo=UTC).timestamp())
    oid = _commit(tmp_path, {"a": b"1"}, author_time=author, committer_time=committer)
    assert churn(repo, [repo.commit(oid)]).files[0].weeks == {"2027-W01": 1}


def test_churn_timestamp_outside_the_calendar_is_refused(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    oid = _commit(tmp_path, {"a": b"1"}, author_time=10**18)
    with pytest.raises(GitFormatError, match="out of range"):
        churn(repo, [repo.commit(oid)])


def test_churn_ranks_by_changes_then_path_and_truncates(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    first = _commit(tmp_path, {"b": b"1", "a": b"1", "c": b"1"})
    second = _commit(tmp_path, {"b": b"2", "a": b"1", "c": b"1"}, [first])
    third = _commit(tmp_path, {"b": b"3", "a": b"2", "c": b"1"}, [second])
    commits = [repo.commit(third), repo.commit(second), repo.commit(first)]
    files = churn(repo, commits).files
    assert [(f.path, f.changes) for f in files] == [("b", 3), ("a", 2), ("c", 1)]
    assert [f.path for f in churn(repo, commits, top=2).files] == ["b", "a"]


def test_churn_reports_the_newest_change_and_weeks_per_file(tmp_path: Path) -> None:
    repo = _init_bare(tmp_path)
    day = 86_400
    first = _commit(tmp_path, {"a": b"1"}, author_time=BASE_TIME)
    second = _commit(tmp_path, {"a": b"2"}, [first], author_time=BASE_TIME + day)
    third = _commit(tmp_path, {"a": b"3"}, [second], author_time=BASE_TIME + 60 * day)
    commits = [repo.commit(third), repo.commit(second), repo.commit(first)]
    (entry,) = churn(repo, commits).files
    assert entry.last_oid == third
    assert entry.changes == 3
    assert sum(entry.weeks.values()) == 3
    assert len(entry.weeks) == 2


def test_churn_of_no_commits_is_empty(tmp_path: Path) -> None:
    assert churn(_init_bare(tmp_path), []).files == []


def test_churn_rejects_a_top_below_one(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        churn(_init_bare(tmp_path), [], top=0)


_GIT_REQUIRED = pytest.mark.skipif(git_executable() is None, reason="git is not installed")


def _build_with_git(work: Path, plan: History) -> Path:
    """Write the history with ``git fast-import`` and keep refs only for the tips.

    Returns:
        The work tree, whose object store holds every commit of the plan. Commits
        that carry no ref are unreachable, which is what ``git rev-list --all`` checks.
    """
    home = work.parent / "home"
    home.mkdir(exist_ok=True)
    work.mkdir()
    run_git(work, ["init", "-q"], home=home)
    stream = bytearray()
    for index, (parents, when, files) in enumerate(
        zip(plan.parents, plan.times, plan.files, strict=True)
    ):
        message = f"commit {index}\n".encode()
        ident = f"{_IDENTITY} {when} +0000"
        stream += f"commit refs/heads/c{index}\nmark :{index + 1}\n".encode()
        stream += f"author {ident}\ncommitter {ident}\n".encode()
        stream += f"data {len(message)}\n".encode() + message
        if parents:
            stream += f"from :{parents[0] + 1}\n".encode()
        for parent in parents[1:]:
            stream += f"merge :{parent + 1}\n".encode()
        stream += b"deleteall\n"
        for path, content in sorted(files.items()):
            stream += f"M 100644 inline {path}\ndata {len(content)}\n".encode() + content + b"\n"
    run_git(work, ["fast-import", "--quiet"], home=home, stdin=bytes(stream))
    for index in range(len(plan.parents)):
        if index not in plan.tips:
            run_git(work, ["update-ref", "-d", f"refs/heads/c{index}"], home=home)
    return work


def _git_changed_paths(work: Path, commit: Commit) -> list[str]:
    """List the changed paths of a commit as ``git diff-tree`` reports them."""
    home = work.parent / "home"
    parent = list(commit.parents[:1])
    output = run_git(
        work,
        [
            "diff-tree",
            "-r",
            "--name-only",
            "--no-renames",
            "--root",
            "--no-commit-id",
            *parent,
            commit.oid,
        ],
        home=home,
    )
    return sorted(output.decode("utf-8").splitlines())


@_GIT_REQUIRED
@DIFFERENTIAL
@given(histories())
def test_walk_matches_rev_list_and_changed_paths_match_diff_tree(
    tmp_path_factory: pytest.TempPathFactory, plan: History
) -> None:
    work = _build_with_git(tmp_path_factory.mktemp("git") / "work", plan)
    home = work.parent / "home"
    repo = Repository.open(work)
    tips = run_git(work, ["for-each-ref", "--format=%(objectname)", "refs/heads"], home=home)
    tip_oids = tips.decode("ascii").split()
    commits = walk(repo, tip_oids, Limits().max_commits)

    # H2: same commits, same parents, as `git rev-list --parents --all`.
    expected_graph: dict[str, tuple[str, ...]] = {}
    for line in run_git(work, ["rev-list", "--parents", "--all"], home=home).decode().splitlines():
        oid, *parents = line.split()
        expected_graph[oid] = tuple(parents)
    assert {c.oid: c.parents for c in commits} == expected_graph
    _assert_topological(commits)

    # H3: same changed paths as `git diff-tree`, commit by commit.
    counts: Counter[str] = Counter()
    last: dict[str, str] = {}
    for commit in commits:
        ours = changed_paths(repo, commit)
        assert ours == _git_changed_paths(work, commit)
        for path in ours:
            counts[path] += 1
            last.setdefault(path, commit.oid)

    result = churn(repo, commits, top=Limits().max_commits)
    assert {f.path: f.changes for f in result.files} == dict(counts)
    assert {f.path: f.last_oid for f in result.files} == last
    for entry in result.files:
        assert sum(entry.weeks.values()) == entry.changes
