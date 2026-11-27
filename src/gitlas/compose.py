"""A cross-repository view of the graph that keeps edge direction.

graphify's ``merge-graphs`` flattens everything to an undirected graph, and direction is
exactly what impact analysis needs: "who depends on validate_token" and "what does
validate_token depend on" are different questions. So the composite is built here, from
graphify's own ``prefix_graph_for_global`` (which copies each repo graph, class and edge
attributes intact, under ``<repo>::`` ids) plus the Tier 1 edges from ``crossrepo.link``,
and finally upstream's shared-type pass.

Every node's ``source_file`` is rewritten to ``<repo>/<path>`` in the copy, so a pack
built on the composite cites which repository a line lives in. The original path is kept
in ``local_source_file``; per-repo graphs in the store are never modified.

A composite is only rebuilt when a member graph's build epoch or the cross-repo edge set
changes, so repeated questions against a stable vault reuse one object.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING

import networkx as nx

from gitlas.compat import adapter

if TYPE_CHECKING:  # pragma: no cover
    import sqlite3

__all__ = ["SEP", "CompositeCache", "build", "cache_key", "split_id"]

SEP = "::"


def split_id(node_id: str) -> tuple[str | None, str]:
    """``billing::src_charge`` -> (``billing``, ``src_charge``); unprefixed -> (None, id)."""
    if SEP in node_id:
        repo_id, local = node_id.split(SEP, 1)
        return repo_id, local
    return None, node_id


def uid_to_graphify(conn: sqlite3.Connection, repo_id: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT stable_uid, graphify_id FROM node_identity "
        "WHERE repo_id = ? AND removed_at_sha IS NULL",
        (repo_id,),
    ).fetchall()
    return {r["stable_uid"]: r["graphify_id"] for r in rows}


def cache_key(conn: sqlite3.Connection, members: list[tuple[str, int]]) -> tuple:
    """Changes whenever a member graph is rebuilt or the cross-repo links are recomputed.

    ``link_all`` deletes and reinserts every row, so the max rowid moves on every relink
    even when the edge count happens to stay the same.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(rowid), 0) AS m FROM xrepo_edges"
    ).fetchone()
    return (tuple(sorted(members)), row["n"], row["m"])


def build(
    conn: sqlite3.Connection,
    parts: list[tuple[str, nx.DiGraph]],
    docs: dict[str, dict[str, str]] | None = None,
) -> tuple[nx.DiGraph, dict[str, str]]:
    """Compose per-repo graphs into one directed graph. Returns (graph, prefixed docs)."""
    prefixed_graphs: list[nx.DiGraph] = []
    merged_docs: dict[str, str] = {}
    for repo_id, graph in parts:
        prefixed = adapter.prefix_for_repo(graph, repo_id)
        if not prefixed.is_directed():
            # graphify returns a copy of the same class; guard anyway, because silently
            # composing an undirected member would undo the reason this module exists.
            prefixed = nx.DiGraph(prefixed)
        for _, data in prefixed.nodes(data=True):
            source = data.get("source_file")
            if source:
                data["local_source_file"] = source
                data["source_file"] = f"{repo_id}/{source}"
        prefixed_graphs.append(prefixed)
        for local_id, text in (docs or {}).get(repo_id, {}).items():
            merged_docs[f"{repo_id}{SEP}{local_id}"] = text

    merged = nx.compose_all(prefixed_graphs) if prefixed_graphs else nx.DiGraph()
    members = {repo_id for repo_id, _ in parts}
    reverse = {repo_id: uid_to_graphify(conn, repo_id) for repo_id in members}

    rows = conn.execute(
        "SELECT * FROM xrepo_edges WHERE src_uid NOT LIKE 'repo:%'"
    ).fetchall()
    for row in rows:
        if row["src_repo"] not in members or row["dst_repo"] not in members:
            continue
        src_local = reverse[row["src_repo"]].get(row["src_uid"])
        dst_local = reverse[row["dst_repo"]].get(row["dst_uid"])
        if not src_local or not dst_local:
            continue
        src = f"{row['src_repo']}{SEP}{src_local}"
        dst = f"{row['dst_repo']}{SEP}{dst_local}"
        if src in merged and dst in merged:
            merged.add_edge(
                src,
                dst,
                relation=row["relation"],
                context="cross_repo",
                confidence="EXTRACTED",
                confidence_score=row["confidence"],
                evidence=row["evidence"],
            )

    adapter.link_shared_types(merged)
    return merged, merged_docs


class CompositeCache:
    """Recent composites, keyed by membership and member build epochs (``cache_key``).

    Several slots, because each access scope -- a Space -- composes a different set of
    repositories. A single slot would rebuild on every request that alternates between
    two Spaces; the key already encodes membership, so slots never mix scopes.
    """

    def __init__(self, capacity: int = 8) -> None:
        self._lock = threading.Lock()
        self._capacity = max(1, capacity)
        self._items: OrderedDict[tuple, tuple[nx.DiGraph, dict[str, str]]] = OrderedDict()

    def get(self, key: tuple) -> tuple[nx.DiGraph, dict[str, str]] | None:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: tuple, value: tuple[nx.DiGraph, dict[str, str]]) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._capacity:
                self._items.popitem(last=False)
