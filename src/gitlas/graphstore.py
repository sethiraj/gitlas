"""In-memory custody of loaded graphs.

Invariant 1 in CONTEXT.md: *a query never blocks on a reindex.* That is enforced here
rather than by discipline. ``get()`` returns whatever is currently loaded and does no
I/O beyond a first-touch load; it never stats the file to check for freshness, never
re-parses, and never waits on a rebuild. Only the refresher calls ``swap()``.

The swap itself is a dict assignment under a lock. Readers that already hold the old
graph object keep using it until they finish -- Python's reference counting makes that
safe, and it is why a rebuild landing mid-query cannot produce a half-updated answer.

An LRU cap keeps a fifty-repo vault from holding every graph resident. Eviction is the
one place ``get()`` can be slow, and only for a repo nobody has touched recently.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # pragma: no cover
    import networkx as nx

__all__ = ["GraphStore", "JsonGraphStore", "graph_counts"]

#: Resident graphs. Eight is enough for the repos anyone is actively working across,
#: and small enough that a large vault does not exhaust memory.
DEFAULT_CAPACITY = 8


class GraphStore(Protocol):
    """The seam a Kuzu backend would implement if JSON ever stops scaling.

    ``neighbors`` and ``subgraph`` exist so a future backend can answer them in Cypher
    and hand back a small ``nx`` subgraph -- which is all the reused graphify algorithms
    ever needed. Migration triggers are in CONTEXT.md section 3.
    """

    def get(self, repo_id: str, branch: str) -> nx.DiGraph | None: ...

    def swap(self, repo_id: str, branch: str, graph: nx.DiGraph) -> None: ...

    def invalidate(self, repo_id: str, branch: str | None = None) -> None: ...


class JsonGraphStore:
    """Loads graphify ``graph.json`` files and keeps them resident."""

    def __init__(self, resolve_path, capacity: int = DEFAULT_CAPACITY) -> None:
        """`resolve_path(repo_id, branch) -> Path` locates a graph.json."""
        self._resolve = resolve_path
        self._capacity = max(1, capacity)
        self._graphs: OrderedDict[tuple[str, str], nx.DiGraph] = OrderedDict()
        #: Which build each resident graph came from (the repo's ``graph_epoch``). Without
        #: this a long-lived server cannot tell that some other process rebuilt a graph,
        #: and keeps serving the old one while freshness -- read from the database --
        #: reports it as current. Unknown (None) for graphs loaded on first touch.
        self._epochs: dict[tuple[str, str], int] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ read path

    def get(self, repo_id: str, branch: str) -> nx.DiGraph | None:
        """Return the resident graph, loading it on first touch.

        Deliberately does not check whether the file on disk has changed. Freshness is
        reported to the caller as metadata, not resolved by blocking them.
        """
        key = (repo_id, branch)
        with self._lock:
            graph = self._graphs.get(key)
            if graph is not None:
                self._graphs.move_to_end(key)
                return graph

        loaded = self._load(repo_id, branch)
        if loaded is None:
            return None
        with self._lock:
            # Another thread may have loaded it while we were parsing; prefer theirs so
            # two callers never hold different objects for the same key.
            existing = self._graphs.get(key)
            if existing is not None:
                return existing
            self._insert(key, loaded)
            return loaded

    def _load(self, repo_id: str, branch: str) -> nx.DiGraph | None:
        from gitlas.retrieve.pack import load_graph

        path = Path(self._resolve(repo_id, branch))
        if not path.exists():
            return None
        try:
            return load_graph(path)
        except (OSError, ValueError):
            # A torn or corrupt graph must not take down the process. The refresher will
            # rewrite it on the next sync.
            return None

    # ----------------------------------------------------------------- write path

    def swap(
        self, repo_id: str, branch: str, graph: nx.DiGraph, epoch: int | None = None
    ) -> None:
        """Publish a newly built graph. Readers holding the old object are undisturbed."""
        with self._lock:
            self._insert((repo_id, branch), graph)
            if epoch is not None:
                self._epochs[(repo_id, branch)] = epoch

    def reload(
        self, repo_id: str, branch: str, epoch: int | None = None
    ) -> nx.DiGraph | None:
        """Re-read from disk and publish. Called by the refresher, never the read path."""
        loaded = self._load(repo_id, branch)
        if loaded is not None:
            self.swap(repo_id, branch, loaded, epoch)
        else:
            self.invalidate(repo_id, branch)
        return loaded

    def epoch(self, repo_id: str, branch: str) -> int | None:
        with self._lock:
            return self._epochs.get((repo_id, branch))

    def invalidate(self, repo_id: str, branch: str | None = None) -> None:
        with self._lock:
            for key in [
                k for k in self._graphs if k[0] == repo_id and (branch is None or k[1] == branch)
            ]:
                self._graphs.pop(key, None)
                self._epochs.pop(key, None)

    def _insert(self, key: tuple[str, str], graph: nx.DiGraph) -> None:
        self._graphs[key] = graph
        self._graphs.move_to_end(key)
        while len(self._graphs) > self._capacity:
            evicted, _ = self._graphs.popitem(last=False)
            self._epochs.pop(evicted, None)

    # ------------------------------------------------------------------ inspection

    @property
    def resident(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self._graphs)


def graph_counts(graph: nx.DiGraph | None) -> tuple[int, int]:
    if graph is None:
        return 0, 0
    return graph.number_of_nodes(), graph.number_of_edges()
