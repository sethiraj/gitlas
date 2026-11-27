"""Small algorithms we own outright rather than borrow.

graphify implements equivalents behind private names (``serve._bfs``). Depending on a
private symbol from a package that releases every 1-2 days is a liability for something
this small, so we keep our own. The *idea* -- refusing to expand through hub nodes -- is
graphify's and is worth crediting: without it a single well-connected utility module
pulls the entire graph into every traversal.

Reference: graphify (MIT), https://github.com/safishamsi/graphify
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    import networkx as nx

#: Never treat a node as a hub below this degree, however skewed the distribution.
#: On a small graph the 99th percentile can be 3, which would refuse to traverse at all.
MIN_HUB_DEGREE = 50


def hub_threshold(graph: nx.Graph) -> int:
    """Degree above which a node is a hub and may be reported but not expanded through."""
    degrees = sorted(d for _, d in graph.degree())
    if not degrees:
        return MIN_HUB_DEGREE
    idx = max(0, int(len(degrees) * 0.99) - 1)
    return max(MIN_HUB_DEGREE, degrees[idx])


def bfs(
    graph: nx.Graph,
    seeds: Iterable[str],
    depth: int = 2,
    *,
    threshold: int | None = None,
) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """Breadth-first expansion from `seeds`, refusing to expand *through* hubs.

    Hubs still appear in the result when a seed reaches them -- knowing that a symbol
    touches ``utils.log`` is useful. What we refuse is to then pull in ``utils.log``'s
    other 400 neighbours, which is how a 2000-token budget gets spent on noise.

    Seeds are always expanded, even if they are hubs: if you asked about the hub, the
    hub is the subject.

    Returns ``({node: hop_distance}, edges_traversed)``. The distance matters to the
    caller: a node one hop from what you asked about is context, and a node two hops
    away that matched nothing lexically is usually filler.
    """
    seed_set = {s for s in seeds if s in graph}
    if not seed_set:
        return {}, []

    limit = hub_threshold(graph) if threshold is None else threshold

    visited: dict[str, int] = dict.fromkeys(seed_set, 0)
    edges: list[tuple[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    queue: deque[tuple[str, int]] = deque((s, 0) for s in seed_set)

    directed = graph.is_directed()

    while queue:
        node, dist = queue.popleft()
        if dist >= depth:
            continue
        # A hub that is not itself a seed is a wall: we record how we got here, but we
        # do not walk onward through it.
        if node not in seed_set and graph.degree(node) > limit:
            continue

        for neighbour, edge in _incident(graph, node, directed):
            if edge not in seen_edges:
                seen_edges.add(edge)
                edges.append(edge)
            if neighbour not in visited:
                visited[neighbour] = dist + 1
                queue.append((neighbour, dist + 1))

    return visited, edges


def _incident(graph, node: str, directed: bool):
    """Yield ``(neighbour, edge)`` in both directions, preserving true edge direction.

    Traversal must ignore direction while the recorded edge must not. "Who calls
    validate_token" is at least as useful as "what does validate_token call", so
    following successors alone -- which is what ``DiGraph.neighbors`` does -- makes half
    of every question unanswerable. The edge tuple keeps source and target as stored, so
    the rendered pack still reads ``caller --calls--> callee``.
    """
    if not directed:
        for neighbour in graph.neighbors(node):
            yield neighbour, (node, neighbour)
        return
    for successor in graph.successors(node):
        yield successor, (node, successor)
    for predecessor in graph.predecessors(node):
        yield predecessor, (predecessor, node)
