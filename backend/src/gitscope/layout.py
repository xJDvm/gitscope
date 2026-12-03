"""Lane layout of the commit graph, in the style of ``git log --graph``.

The input is a list of commits in walk order, newest first, as
:func:`gitscope.history.walk` returns them: every commit precedes its parents.
Each commit is placed on a lane, a column of the graph. A lane waits for the
id of the commit that is expected next on it; a commit takes the lane that
waits for it, or a free one, and its first parent continues on that lane. Other
parents take free lanes. A lane is released when its line ends, so a merge
frees the lane of the merged branch for later commits.

A parent that is not in the list gets a stub edge that runs from the child to
the bottom of the graph and keeps the child's lane reserved until then.
"""

import heapq
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from gitscope.objects import Commit, Oid

_PALETTE: Final = 8


@dataclass(frozen=True, slots=True)
class Node:
    """A commit placed in the graph.

    Attributes:
        oid: Id of the commit.
        row: Position of the commit in the input, starting at 0.
        lane: Column of the commit, starting at 0.
        color: Palette index, ``lane`` modulo 8.
    """

    oid: Oid
    row: int
    lane: int
    color: int


@dataclass(frozen=True, slots=True)
class Edge:
    """A line from a child down to one of its parents, or to the bottom.

    Attributes:
        from_row: Row of the child; the edge starts at the child.
        from_lane: Lane of the child.
        to_row: Row of the parent, or the number of commits for a stub edge.
            Always greater than ``from_row``.
        to_lane: Lane of the parent, or the child's lane for a stub edge.
        color: Palette index of the lane the edge ends in, ``to_lane`` modulo 8.
    """

    from_row: int
    from_lane: int
    to_row: int
    to_lane: int
    color: int


@dataclass(frozen=True, slots=True)
class Graph:
    """The positioned commits and the lines between them.

    Attributes:
        nodes: One node per input commit, in input order.
        edges: Lines from each child to each parent in the input, and stub edges
            to parents outside the input.
        lanes: Number of lanes used; at most the number of commits.
    """

    nodes: list[Node]
    edges: list[Edge]
    lanes: int


def layout(commits: Sequence[Commit]) -> Graph:
    """Assign rows, lanes and edges to commits given in walk order.

    Args:
        commits: Commits with distinct ids, every commit before its parents that
            are also in the sequence. Parents missing from the sequence produce
            stub edges.

    Returns:
        The positioned graph. The result is a function of ``commits`` alone.

    Raises:
        ValueError: If two commits share an id, or a commit appears after one of
            its parents.
    """
    walked = {commit.oid for commit in commits}
    if len(walked) != len(commits):
        raise ValueError("commits must have distinct ids")
    bottom = len(commits)
    # The id each lane waits for, None when the lane is free or reserved by a stub.
    expected: list[Oid | None] = []
    # Lane that waits for each id, for ids that are in the sequence.
    lane_of: dict[Oid, int] = {}
    # Min-heap of lanes that are free and may be reused.
    free: list[int] = []
    # Children still waiting for each id: (child row, child lane).
    arrivals: dict[Oid, list[tuple[int, int]]] = {}
    placed: set[Oid] = set()
    nodes: list[Node] = []
    edges: list[Edge] = []

    for row, commit in enumerate(commits):
        placed.add(commit.oid)
        lane = lane_of.pop(commit.oid, None)
        if lane is None:
            lane = _claim(expected, free)
        else:
            expected[lane] = None
        for child_row, child_lane in arrivals.pop(commit.oid, ()):
            edges.append(Edge(child_row, child_lane, row, lane, lane % _PALETTE))
        nodes.append(Node(commit.oid, row, lane, lane % _PALETTE))

        stubbed = False
        # Duplicate parent entries would draw the same line twice.
        for index, parent in enumerate(dict.fromkeys(commit.parents)):
            if parent in placed:
                raise ValueError(f"commit {commit.oid} comes after its parent {parent}")
            if parent not in walked:
                # A stub keeps the lane reserved, so no later commit draws over it.
                if not stubbed:
                    edges.append(Edge(row, lane, bottom, lane, lane % _PALETTE))
                    stubbed = True
                continue
            if parent not in lane_of:
                target = lane if index == 0 else _claim(expected, free)
                expected[target] = parent
                lane_of[parent] = target
            arrivals.setdefault(parent, []).append((row, lane))

        if not stubbed and expected[lane] is None:
            heapq.heappush(free, lane)

    return Graph(nodes=nodes, edges=edges, lanes=len(expected))


def _claim(expected: list[Oid | None], free: list[int]) -> int:
    """Return the lowest free lane, or a new lane appended to ``expected``."""
    if free:
        return heapq.heappop(free)
    expected.append(None)
    return len(expected) - 1
