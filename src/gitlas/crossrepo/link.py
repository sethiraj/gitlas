"""Joining imports to publishers, across every repository in the vault.

Two kinds of edge come out:

* **Repository dependencies** (``depends_on``): billing imports a package that acme-auth
  publishes. Exact on both ends, so confidence 1.0.
* **Symbol links**: ``charge()`` in billing references ``validate_token()`` in acme-auth.
  For Python the provider file is derived from the module path, so the match is exact.
  For npm the symbol is found by name inside the provider package, which is weaker, and
  the confidence and evidence say so.

When two repositories publish the same import root, nothing is linked: picking one would
be a guess, and a wrong cross-repo edge is worse than a missing one because an impact
report built on it sends people to the wrong codebase. Such collisions are counted and
reported instead.

Links are recomputed for the whole vault in one pass. That is simple and correct; it is
also O(files in the vault), which is the known cost to revisit if vaults get large.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from gitlas import db as _db
from gitlas.crossrepo import imports as _imports
from gitlas.crossrepo import manifests as _manifests
from gitlas.git import plumbing

__all__ = ["DEPENDS_ON", "LinkResult", "XEdge", "dependencies", "link_all", "repo_uid"]

DEPENDS_ON = "depends_on"
REFERENCES = "references"  # a symbol in one repo uses a symbol in another
IMPORTS_FROM = "imports_from"  # a file imports a symbol, with no narrower user found
TIER = "1"
_ECOSYSTEM_OF_SITE = {"python": "python", "npm": "npm", "go": "go"}


def repo_uid(repo_id: str) -> str:
    return f"repo:{repo_id}"


@dataclass(frozen=True)
class XEdge:
    src_repo: str
    src_uid: str
    dst_repo: str
    dst_uid: str
    relation: str
    tier: str
    confidence: float
    evidence: str


@dataclass
class LinkResult:
    repos: int = 0
    providers: int = 0
    sites: int = 0
    edges: list[XEdge] = field(default_factory=list)
    #: Import roots published by more than one repo; left unlinked on purpose.
    ambiguous: list[str] = field(default_factory=list)

    @property
    def dependencies(self) -> list[XEdge]:
        return [e for e in self.edges if e.relation == DEPENDS_ON]

    def summary(self) -> str:
        deps = len(self.dependencies)
        symbols = len(self.edges) - deps
        noun = "dependency" if deps == 1 else "dependencies"
        text = f"{deps} cross-repo {noun}, {symbols} symbol link(s) across {self.repos} repo(s)"
        if self.ambiguous:
            text += (
                f"; {len(self.ambiguous)} import root(s) published by several repos "
                "left unlinked"
            )
        return text


# ---------------------------------------------------------------------------- matching


def _npm_package(module: str) -> str:
    parts = module.split("/")
    return "/".join(parts[:2]) if module.startswith("@") and len(parts) > 1 else parts[0]


class _ProviderIndex:
    def __init__(self, providers: list[_manifests.Provided]) -> None:
        self.by_root: dict[tuple[str, str], list[_manifests.Provided]] = defaultdict(list)
        for provided in providers:
            for root in provided.import_roots:
                self.by_root[(provided.ecosystem, root)].append(provided)
        self.go_modules = sorted(
            (p for p in providers if p.ecosystem == "go"), key=lambda p: -len(p.name)
        )

    def match(self, site: _imports.ImportSite) -> tuple[_manifests.Provided | None, str | None]:
        """(provider, ambiguous_root). At most one of the two is set."""
        eco = _ECOSYSTEM_OF_SITE.get(site.ecosystem)
        if eco == "python":
            root = site.module.split(".")[0]
            candidates = self.by_root.get(("python", root)) or self.by_root.get(
                ("python", _manifests.norm_python(root)), []
            )
        elif eco == "npm":
            root = _npm_package(site.module)
            candidates = self.by_root.get(("npm", root), [])
        elif eco == "go":
            candidates = [
                p for p in self.go_modules
                if site.module == p.name or site.module.startswith(p.name + "/")
            ][:1]
            root = candidates[0].name if candidates else site.module
        else:
            return None, None

        repos = {p.repo_id for p in candidates}
        if not candidates:
            return None, None
        if len(repos) > 1:
            return None, root
        return candidates[0], None


# ------------------------------------------------------------------------ graph lookup


class _GraphIndex:
    def __init__(self, graph) -> None:
        self.by_file_label: dict[tuple[str, str], str] = {}
        self.by_label: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.file_node: dict[str, str] = {}
        if graph is None:
            return
        for node_id, attrs in graph.nodes(data=True):
            source = str(attrs.get("source_file") or "").replace("\\", "/")
            label = str(attrs.get("label") or "")
            if not source or not label:
                continue
            self.by_file_label[(source, label)] = str(node_id)
            self.by_label[label].append((source, str(node_id)))
            if PurePosixPath(source).name == label:
                self.file_node[source] = str(node_id)

    def symbol(self, name: str, files: list[str]) -> tuple[str, str] | None:
        for path in files:
            for label in (f"{name}()", name):
                node_id = self.by_file_label.get((path, label))
                if node_id:
                    return path, node_id
        return None

    def unique_by_name(self, name: str, under: str) -> tuple[str, str] | None:
        prefix = f"{under}/" if under else ""
        hits = [
            (path, node_id)
            for label in (f"{name}()", name)
            for path, node_id in self.by_label.get(label, [])
            if path.startswith(prefix)
        ]
        return hits[0] if len(hits) == 1 else None


def _python_files(provider: _manifests.Provided, module: str) -> list[str]:
    base = f"{provider.source_base}/" if provider.source_base else ""
    path = module.replace(".", "/")
    return [f"{base}{path}.py", f"{base}{path}/__init__.py"]


# --------------------------------------------------------------------------------- join


def _repo_state(vault, record):
    ref = record.indexed_sha or "HEAD"
    files = list(plumbing.ls_tree_blobs(record.root, ref))
    branch = record.indexed_branch or record.tracked_branch or "detached"
    graph = vault.store.get(record.repo_id, branch) if record.indexed_sha else None
    return files, _GraphIndex(graph), vault.uid_lookup(record.repo_id)


def link_all(vault) -> LinkResult:
    """Recompute and store every cross-repo edge in the vault."""
    records = vault.list_repos()
    result = LinkResult(repos=len(records))
    state = {r.repo_id: (r, *_repo_state(vault, r)) for r in records if r.root.is_dir()}

    providers = [
        provided
        for record, files, _, _ in state.values()
        for provided in _manifests.discover(record.root, record.repo_id, files)
    ]
    result.providers = len(providers)
    index = _ProviderIndex(providers)

    edges: dict[tuple[str, str, str, str, str], XEdge] = {}
    ambiguous: set[str] = set()

    def keep(edge: XEdge) -> None:
        key = (edge.src_repo, edge.src_uid, edge.dst_repo, edge.dst_uid, edge.relation)
        current = edges.get(key)
        if current is None or edge.confidence > current.confidence:
            edges[key] = edge

    for repo_id, (record, files, consumer, consumer_uid) in state.items():
        for site in _imports.sites(record.root, repo_id, files):
            result.sites += 1
            provider, clash = index.match(site)
            if clash:
                ambiguous.add(clash)
            if provider is None or provider.repo_id == repo_id:
                continue

            where = f"{site.file}:L{site.line}"
            keep(
                XEdge(
                    repo_id, repo_uid(repo_id), provider.repo_id, repo_uid(provider.repo_id),
                    DEPENDS_ON, TIER, 1.0,
                    f"{where} imports {site.module}; {provider.repo_id} publishes "
                    f"{provider.name} ({provider.manifest})",
                )
            )

            _, _, target_graph, target_uid = state[provider.repo_id]
            for name in site.names:
                if provider.ecosystem == "python":
                    hit = target_graph.symbol(name, _python_files(provider, site.module))
                    confidence = 1.0
                    if hit is None:
                        # Re-exported through a package __init__: found by name inside the
                        # package, which is weaker than a path match.
                        hit = target_graph.unique_by_name(name, provider.source_base)
                        confidence = 0.8
                else:
                    hit = target_graph.unique_by_name(name, provider.source_base)
                    confidence = 0.9
                if hit is None:
                    continue
                target_path, target_node = hit
                dst_uid = target_uid(target_node)
                if dst_uid is None:
                    continue

                users = [user for imported, user in site.used_by if imported == name]
                sources = [
                    (consumer.by_file_label.get((site.file, user)), REFERENCES) for user in users
                ] or [(consumer.file_node.get(site.file), IMPORTS_FROM)]
                for source_node, relation in sources:
                    src_uid = consumer_uid(source_node) if source_node else None
                    if src_uid is None:
                        continue
                    keep(
                        XEdge(
                            repo_id, src_uid, provider.repo_id, dst_uid, relation, TIER,
                            confidence,
                            f"{where} `{site.module}` -> {provider.repo_id}:{target_path}:{name}",
                        )
                    )

    result.edges = list(edges.values())
    result.ambiguous = sorted(ambiguous)
    _store(vault.conn, result.edges)
    return result


def _store(conn, edges: list[XEdge]) -> None:
    with _db.transaction(conn):
        conn.execute("DELETE FROM xrepo_edges")
        conn.executemany(
            "INSERT INTO xrepo_edges (src_repo, src_uid, dst_repo, dst_uid, relation, tier, "
            "confidence, evidence) VALUES (?,?,?,?,?,?,?,?)",
            [
                (e.src_repo, e.src_uid, e.dst_repo, e.dst_uid, e.relation, e.tier,
                 e.confidence, e.evidence)
                for e in edges
            ],
        )


def dependencies(conn) -> list[tuple[str, str, str]]:
    """(from repo, to repo, evidence) for every stored repository dependency."""
    rows = conn.execute(
        "SELECT src_repo, dst_repo, evidence FROM xrepo_edges WHERE relation = ? "
        "ORDER BY src_repo, dst_repo",
        (DEPENDS_ON,),
    ).fetchall()
    return [(r["src_repo"], r["dst_repo"], r["evidence"] or "") for r in rows]
