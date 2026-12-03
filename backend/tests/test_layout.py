"""Tests for the lane layout of ``gitscope.layout``.

Commits are plain objects built in memory: the layout reads only ids and
parents, so no repository is needed. The property tests draw random DAGs in
topological order, with some commits left out of the list so that their
children get stub edges, and check invariants L1 to L5 of the design.
"""

import heapq
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from gitscope.layout import Edge, Graph, Node, layout
from gitscope.objects import Commit, Oid, Signature

PROPERTY = settings(max_examples=100, deadline=None)
_SIGNATURE: Final = Signature(
    name="layout tests", email="tests@example.com", timestamp=0, tz="+0000"
)
_TREE: Final = f"{0:040x}"


def _oid(index: int) -> Oid:
    """Return a distinct, well-formed id for the commit with ``index``."""
    return f"{index + 1:040x}"


def _commit(index: int, parents: Sequence[int]) -> Commit:
    """Build commit ``index`` whose parents are the commits with the given indices."""
    return Commit(
        oid=_oid(index),
        tree=_TREE,
        parents=tuple(_oid(parent) for parent in parents),
        author=_SIGNATURE,
        committer=_SIGNATURE,
        message="",
    )


def _chain(parents: Sequence[Sequence[int]]) -> list[Commit]:
    """Build commits in index order, which is also a valid walk order for the tests."""
    return [_commit(index, parent_list) for index, parent_list in enumerate(parents)]


def test_empty_history_has_no_lanes() -> None:
    assert layout([]) == Graph(nodes=[], edges=[], lanes=0)


def test_single_commit_sits_on_the_first_lane() -> None:
    graph = layout([_commit(0, [])])
    assert graph == Graph(nodes=[Node(_oid(0), 0, 0, 0)], edges=[], lanes=1)


def test_linear_history_uses_one_lane() -> None:
    graph = layout(_chain([[1], [2], []]))
    assert [node.lane for node in graph.nodes] == [0, 0, 0]
    assert graph.edges == [Edge(0, 0, 1, 0, 0), Edge(1, 0, 2, 0, 0)]
    assert graph.lanes == 1


def test_branch_and_merge_use_two_lanes_and_release_the_second() -> None:
    # 0 merges 1 and 2, which both continue from 3; 4 is an unrelated root.
    graph = layout(_chain([[1, 2], [3], [3], [], []]))
    assert [(node.row, node.lane) for node in graph.nodes] == [
        (0, 0),
        (1, 0),
        (2, 1),
        (3, 0),
        (4, 0),
    ]
    assert graph.edges == [
        Edge(0, 0, 1, 0, 0),
        Edge(0, 0, 2, 1, 1),
        Edge(1, 0, 3, 0, 0),
        Edge(2, 1, 3, 0, 0),
    ]
    assert graph.lanes == 2


def test_octopus_merge_of_three_parents_opens_three_lanes() -> None:
    graph = layout(_chain([[1, 2, 3], [4], [4], [4], []]))
    assert [node.lane for node in graph.nodes] == [0, 0, 1, 2, 0]
    arriving = sorted(edge.from_lane for edge in graph.edges if edge.to_row == 4)
    assert arriving == [0, 1, 2]
    assert graph.lanes == 3


def test_lane_colors_wrap_around_at_eight() -> None:
    # The merge opens nine lanes; the ninth parent lands on lane 8, color 0.
    graph = layout(_chain([list(range(1, 10))] + [[] for _ in range(9)]))
    assert graph.lanes == 9
    ninth = graph.nodes[9]
    assert (ninth.lane, ninth.color) == (8, 0)
    assert all(node.color == node.lane % 8 for node in graph.nodes)


def test_missing_parent_becomes_a_stub_edge_to_the_bottom() -> None:
    graph = layout([_commit(0, [1])])
    assert graph == Graph(nodes=[Node(_oid(0), 0, 0, 0)], edges=[Edge(0, 0, 1, 0, 0)], lanes=1)


def test_missing_parents_of_one_commit_draw_a_single_stub() -> None:
    graph = layout([_commit(0, [7, 8, 9])])
    assert graph.edges == [Edge(0, 0, 1, 0, 0)]
    assert graph.lanes == 1


def test_stub_keeps_its_lane_reserved_until_the_bottom() -> None:
    # Commit 0 continues into a parent outside the list, so lane 0 stays busy and
    # the unrelated root 1 must not take it.
    graph = layout([_commit(0, [9]), _commit(1, [])])
    assert [node.lane for node in graph.nodes] == [0, 1]
    assert graph.lanes == 2


def test_missing_second_parent_is_drawn_from_the_child_lane() -> None:
    graph = layout([_commit(0, [1, 9]), _commit(1, [])])
    assert set(graph.edges) == {Edge(0, 0, 1, 0, 0), Edge(0, 0, 2, 0, 0)}
    assert len(graph.edges) == 2
    assert graph.lanes == 1


def test_duplicate_parent_entries_draw_one_edge() -> None:
    graph = layout([_commit(0, [1, 1]), _commit(1, [])])
    assert graph.edges == [Edge(0, 0, 1, 0, 0)]


def test_parent_listed_before_its_child_is_refused() -> None:
    with pytest.raises(ValueError, match="comes after its parent"):
        layout([_commit(0, []), _commit(1, [0])])


def test_commit_listed_as_its_own_parent_is_refused() -> None:
    with pytest.raises(ValueError, match="comes after its parent"):
        layout([_commit(0, [0])])


def test_duplicate_commit_ids_are_refused() -> None:
    with pytest.raises(ValueError, match="distinct ids"):
        layout([_commit(0, []), _commit(0, [])])


@dataclass(frozen=True)
class Case:
    """A walk-ordered list of commits, with some parents left out of the list.

    Attributes:
        commits: The commits in walk order, children before parents.
    """

    commits: list[Commit]


def _walk_order(
    kept: Sequence[int], parents: Sequence[Sequence[int]], keys: dict[int, int]
) -> list[int]:
    """Order ``kept`` so that children precede parents, breaking ties by ``keys``.

    Kahn's algorithm on the kept subgraph: a commit becomes ready once all of its
    kept children are emitted, and the ready commit with the smallest key goes first.
    """
    in_set = set(kept)
    waiting = dict.fromkeys(kept, 0)
    for index in kept:
        for parent in parents[index]:
            if parent in in_set:
                waiting[parent] += 1
    ready = [(keys[index], index) for index in kept if waiting[index] == 0]
    heapq.heapify(ready)
    order: list[int] = []
    while ready:
        _, index = heapq.heappop(ready)
        order.append(index)
        for parent in parents[index]:
            if parent in in_set:
                waiting[parent] -= 1
                if waiting[parent] == 0:
                    heapq.heappush(ready, (keys[parent], parent))
    return order


@st.composite
def cases(draw: st.DrawFn) -> Case:
    """Draw a random DAG, keep a random subset of its commits, and order them."""
    size = draw(st.integers(min_value=0, max_value=12))
    parents: list[list[int]] = []
    for index in range(size):
        if index == 0:
            parents.append([])
        else:
            parents.append(
                draw(
                    st.lists(st.integers(min_value=0, max_value=index - 1), max_size=3, unique=True)
                )
            )
    kept = [index for index in range(size) if draw(st.booleans())]
    keys = {index: draw(st.integers(min_value=0, max_value=1_000)) for index in kept}
    order = _walk_order(kept, parents, keys)
    return Case(commits=[_commit(index, parents[index]) for index in order])


@PROPERTY
@given(cases())
def test_layout_invariants_hold_on_random_dags(case: Case) -> None:
    commits = case.commits
    count = len(commits)
    graph = layout(commits)
    row_of = {commit.oid: row for row, commit in enumerate(commits)}
    lane_at = [node.lane for node in graph.nodes]

    # L1: one node per row, in input order.
    assert [node.row for node in graph.nodes] == list(range(count))
    assert [node.oid for node in graph.nodes] == [commit.oid for commit in commits]

    # L2: every edge goes downward; the endpoints sit on the lanes of their rows.
    for edge in graph.edges:
        assert edge.to_row > edge.from_row
        assert edge.from_lane == lane_at[edge.from_row]
        if edge.to_row < count:
            assert edge.to_lane == lane_at[edge.to_row]
        else:
            assert edge.to_lane == edge.from_lane

    # L3: every parent link has an edge, and a missing parent has a stub.
    edge_set = {(e.from_row, e.from_lane, e.to_row, e.to_lane) for e in graph.edges}
    for row, commit in enumerate(commits):
        for parent in dict.fromkeys(commit.parents):
            if parent in row_of:
                target = row_of[parent]
                assert (row, lane_at[row], target, lane_at[target]) in edge_set
            else:
                assert (row, lane_at[row], count, lane_at[row]) in edge_set

    # L4: never more lanes than commits, and every lane index is in range.
    assert graph.lanes <= count
    assert all(lane < graph.lanes for lane in lane_at)

    # L5: the same input gives the same graph.
    assert layout(list(commits)) == graph

    assert all(node.color == node.lane % 8 for node in graph.nodes)
    assert all(edge.color == edge.to_lane % 8 for edge in graph.edges)
