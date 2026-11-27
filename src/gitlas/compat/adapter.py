"""The only module in Gitlas permitted to import graphify.

Enforced by ``tests/test_layering.py``. Everything else calls the functions here, so a
breaking upstream release has a blast radius of one file with one test suite.

Capabilities resolve lazily on first use and are cached; ``capabilities()`` returns the
whole table for ``gitlas doctor``. Optional capabilities degrade to an empty result
rather than raising -- a missing cycle-detector should not take down a context pack.
Required ones raise ``CapabilityMissing`` with a message naming what moved.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gitlas.compat import vendored
from gitlas.compat.probe import Candidate, Capability, CapabilityMissing, resolve

if TYPE_CHECKING:  # pragma: no cover
    import networkx as nx

__all__ = [
    "CapabilityMissing",
    "RebuildError",
    "affected_nodes",
    "bfs",
    "build_merge",
    "capabilities",
    "find_import_cycles",
    "god_nodes",
    "graphify_version",
    "link_shared_types",
    "prefix_for_repo",
    "rebuild",
    "resolve_seed",
    "sanitize",
    "slice_file",
]

#: Declared once so `gitlas doctor`, the contract tests and the runtime all read the
#: same source of truth. Order within a tuple matters: public before private before
#: subprocess.
_SPEC: dict[str, tuple[bool, tuple[Candidate, ...]]] = {
    # name: (required, candidates)
    "build_merge": (
        True,
        (Candidate("public", "graphify.build:build_merge", frozenset({"prune_sources"})),),
    ),
    "prefix_for_repo": (
        True,
        (Candidate("public", "graphify.build:prefix_graph_for_global"),),
    ),
    "affected_nodes": (False, (Candidate("public", "graphify.affected:affected_nodes"),)),
    "resolve_seed": (False, (Candidate("public", "graphify.affected:resolve_seed"),)),
    "god_nodes": (False, (Candidate("public", "graphify.analyze:god_nodes"),)),
    "find_import_cycles": (
        False,
        (Candidate("public", "graphify.analyze:find_import_cycles"),),
    ),
    "sanitize": (False, (Candidate("public", "graphify.security:sanitize_label"),)),
    "link_shared_types": (
        False,
        # Added upstream in 0.9.53; absent on older installs, where we skip the pass.
        (Candidate("public", "graphify.cross_repo_types:link_shared_type_declarations"),),
    ),
    "slice_file": (False, (Candidate("public", "graphify.file_slice:read_slice_text"),)),
    # The one private dependency. Signature is byte-identical between 0.9.8 and 0.9.53.
    # It is never called in-process (see _rebuild_child); this entry exists so `doctor`
    # can report whether the fast path is present before we spawn anything.
    "_rebuild_code": (
        False,
        (Candidate("private", "graphify.watch:_rebuild_code", frozenset({"changed_paths"})),),
    ),
}


@cache
def _cap(name: str) -> Capability:
    required, candidates = _SPEC[name]
    return resolve(name, candidates, required=required)


def capabilities() -> dict[str, Capability]:
    """The full resolved table. Backs ``gitlas doctor``."""
    return {name: _cap(name) for name in _SPEC}


def graphify_version() -> str:
    try:
        from importlib.metadata import version

        return version("graphifyy")
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------- rebuild


class RebuildError(RuntimeError):
    """A rebuild subprocess failed."""


def rebuild(
    repo_root: Path,
    out_dir: Path,
    changed: list[Path] | None,
    *,
    force: bool = False,
    no_cluster: bool = False,
    timeout: int = 900,
) -> bool:
    """Re-extract `changed` files (or the whole tree, when None) into `out_dir`.

    Always runs in a subprocess with ``GRAPHIFY_OUT`` preset, because graphify captures
    that value at import time -- see ``_rebuild_child`` for why in-process env mutation
    silently does the wrong thing.

    Passing `changed` is what makes this incremental; without it graphify walks and
    re-hashes the entire worktree.

    Returns True if the graph changed.
    """
    repo_root = Path(repo_root)
    if not repo_root.is_dir():
        # graphify treats a missing root as "nothing to do" and returns cleanly. That
        # turns a typo'd or unmounted repo path into a graph that is permanently empty
        # and permanently "fresh", which is far worse than a loud failure.
        raise RebuildError(f"repository root does not exist or is not a directory: {repo_root}")

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["GRAPHIFY_OUT"] = str(out_dir.resolve())
    env.setdefault("PYTHONUTF8", "1")
    # Louvain seeds from hash randomisation; without this, community ids churn between
    # runs and every rebuild looks like a large diff.
    env["PYTHONHASHSEED"] = "0"

    payload = json.dumps(
        {
            "root": str(Path(repo_root).resolve()),
            "changed": [str(Path(p).resolve()) for p in (changed or [])],
            "force": force,
            "no_cluster": no_cluster,
        }
    )

    proc = subprocess.run(
        [sys.executable, "-m", "gitlas.compat._rebuild_child"],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )

    result = _parse_child(proc.stdout)
    if result is None:
        raise RebuildError(
            f"rebuild subprocess produced no parseable result (exit {proc.returncode}). "
            f"stderr: {proc.stderr.strip()[:800]}"
        )
    if not result.get("ok"):
        raise RebuildError(f"rebuild failed: {result.get('error')}")
    return bool(result.get("changed"))


def _parse_child(stdout: str) -> dict[str, Any] | None:
    """Extract the child's JSON result, tolerating chatter on stdout.

    graphify prints progress lines, which land ahead of our object. Scanning backwards
    from the last line finds ours without needing the child to silence upstream logging.
    """
    for line in reversed([ln for ln in stdout.splitlines() if ln.strip()]):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and "ok" in obj:
            return obj
    return None


# ------------------------------------------------------------------ graph operations


def build_merge(
    new_chunks: list[dict], graph_path: Path, prune_sources: list[str], root: Path
) -> Any:
    """Merge freshly extracted chunks into an existing graph, pruning removed sources."""
    return _cap("build_merge")(
        new_chunks,
        str(graph_path),
        prune_sources,
        directed=True,
        root=str(root),
    )


def prefix_for_repo(graph: nx.Graph, repo_tag: str) -> Any:
    """Namespace a repo graph as ``<tag>::<id>``, preserving class and edge attributes.

    This is the primitive ``merge-graphs`` is not built on, which is why composing
    ourselves keeps edge direction that ``merge-graphs`` flattens away.
    """
    return _cap("prefix_for_repo")(graph, repo_tag)


def affected_nodes(graph: nx.Graph, seed: str, depth: int = 2) -> Any:
    cap = _cap("affected_nodes")
    return cap(graph, seed, depth=depth) if cap.ok else []


def resolve_seed(graph: nx.Graph, query: str) -> Any:
    cap = _cap("resolve_seed")
    return cap(graph, query) if cap.ok else None


def god_nodes(graph: nx.Graph, top_n: int = 10) -> Any:
    cap = _cap("god_nodes")
    return cap(graph, top_n) if cap.ok else []


def find_import_cycles(graph: nx.Graph) -> Any:
    cap = _cap("find_import_cycles")
    return cap(graph) if cap.ok else []


def link_shared_types(merged: nx.Graph) -> int:
    """Upstream's cross-repo ``same_type_as`` pass (0.9.53+). No-op if unavailable."""
    cap = _cap("link_shared_types")
    return int(cap(merged) or 0) if cap.ok else 0


def slice_file(*args: Any, **kwargs: Any) -> Any:
    cap = _cap("slice_file")
    return cap(*args, **kwargs) if cap.ok else None


def sanitize(text: str) -> str:
    """Strip prompt-injection vectors from text bound for a context pack."""
    cap = _cap("sanitize")
    return cap(text) if cap.ok else text


def bfs(graph: nx.Graph, seeds: Any, depth: int = 2) -> Any:
    """Hub-refusing traversal. Ours, not graphify's -- see ``compat/vendored.py``."""
    return vendored.bfs(graph, seeds, depth)
