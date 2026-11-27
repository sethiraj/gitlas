"""Building the traceability graph: requirement -> code -> test.

This is the differentiator. Every incumbent code graph stops at source files; the
question "which requirement does this function implement, and which tests cover it?" is
unanswerable in all of them.

Edges are tiered by how much you should believe them, and the ordering is a direct
response to the measured failure mode of LLM-built graphs, where incorrect relationship
modelling caused 123 of 164 wrong answers:

* **Tier A - explicit reference.** Somebody wrote ``REQ-142`` in a commit message, a
  docstring or a test name. Deterministic, and in most organisations already the working
  convention. ``EXTRACTED``.
* **Tier B - structural join.** A test calls a function; an ADR names a file path. Both
  sides are facts already in the graph or the document. ``EXTRACTED``.
* **Tier C - lexical similarity.** Not built here. Scored, off by default when it lands.
* **Tier D - LLM proposal.** Never written to the graph by any code path. It reaches a
  review file for a human to accept, or it does not exist.

Every edge carries its `evidence` verbatim. An edge a reader cannot check is a bug.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from gitlas.artifacts import classify as _classify
from gitlas.artifacts.ids import DEFAULT_PREFIXES, IdScanner
from gitlas.git import plumbing

if TYPE_CHECKING:  # pragma: no cover
    import networkx as nx

__all__ = ["Artifact", "TraceEdge", "TraceResult", "build"]

#: Relations, and what each one means.
IMPLEMENTS = "implements"  # code -> requirement
COVERS = "covers"  # test -> requirement, or test -> code
DECIDES = "decides"  # adr -> code
REFERENCES = "references"  # anything -> artifact, without a stronger claim

#: How many files one commit may touch before its artifact reference stops meaning
#: anything. A commit saying "REQ-9" that rewrites 400 files is not evidence that all
#: 400 implement REQ-9; it is evidence somebody did a refactor and mentioned a ticket.
MAX_COMMIT_FANOUT = 25


@dataclass(frozen=True)
class Artifact:
    artifact_id: str
    kind: str
    title: str | None = None
    source_file: str | None = None
    source_location: str | None = None


@dataclass(frozen=True)
class TraceEdge:
    src_uid: str
    dst_uid: str
    relation: str
    tier: str
    confidence: float
    evidence: str
    first_seen_sha: str | None = None


@dataclass
class TraceResult:
    artifacts: list[Artifact]
    edges: list[TraceEdge]
    #: (commits referencing an artifact, commits examined) -- the honesty metric.
    commit_coverage: tuple[int, int] = (0, 0)

    def summary(self) -> str:
        hits, total = self.commit_coverage
        pct = f"{hits / total:.0%}" if total else "n/a"
        return (
            f"{len(self.artifacts)} artifact(s), {len(self.edges)} trace edge(s); "
            f"{pct} of commits reference an artifact id"
        )


def artifact_uid(repo_id: str, artifact_id: str) -> str:
    """Artifacts get their own uid namespace, distinct from node stable_uids."""
    return f"art:{repo_id}:{artifact_id}"


def discover_artifacts(root: Path, files: Iterable[str], scanner: IdScanner) -> list[Artifact]:
    """Find artifact documents in the working tree.

    An artifact is a *document* -- a requirement file, an ADR, a Gherkin feature. Its id
    comes from front-matter, its filename, or its first heading, in that order of
    authority.
    """
    found: dict[str, Artifact] = {}
    for rel in files:
        path = Path(root) / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        classification = _classify.classify(rel, text)
        if classification.kind not in ("requirement", "adr", "design", "runbook", "incident"):
            continue

        fields = _classify.front_matter(text)
        candidates: list[str] = []
        if fields.get("id"):
            candidates.extend(scanner.find_ids(fields["id"]))
        candidates.extend(scanner.find_ids(Path(rel).stem))
        if classification.title:
            candidates.extend(scanner.find_ids(classification.title))
        if not candidates:
            # An artifact with no id is still real, but nothing can reference it, so it
            # cannot participate in traceability. Skip rather than invent an id.
            continue

        for artifact_id in candidates:
            found.setdefault(
                artifact_id,
                Artifact(
                    artifact_id=artifact_id,
                    kind=classification.kind,
                    title=classification.title,
                    source_file=rel,
                    source_location="L1",
                ),
            )
    return list(found.values())


def _nodes_by_file(graph: nx.DiGraph) -> dict[str, list[str]]:
    index: dict[str, list[str]] = {}
    for node_id, attrs in graph.nodes(data=True):
        source = attrs.get("source_file")
        if source:
            index.setdefault(str(source).replace("\\", "/"), []).append(str(node_id))
    return index


#: Artifact documents. A requirement that mentions its own id is not an implementation
#: of itself, and an ADR quoting REQ-1 is a reference, not code.
_DOCUMENT_KINDS = frozenset({"requirement", "adr", "design", "runbook", "incident", "doc"})


def _is_code_symbol(label: str) -> bool:
    """Whether a node label names a symbol rather than a sentence.

    graphify emits nodes whose label is docstring prose, so an unfiltered scan reports
    "Session handling. Implements REQ-1." as a thing that implements REQ-1. Identifiers
    never contain whitespace; sentences almost always do. That one test removes the
    entire class of noise.
    """
    label = label.strip()
    return bool(label) and not any(ch.isspace() for ch in label)


def _is_attributable(graph: nx.DiGraph, node_id: str) -> bool:
    """Can this node meaningfully be said to implement or cover something?

    Excludes prose nodes and anything living inside an artifact document -- otherwise
    REQ-1.md ends up implementing REQ-1, which is circular and actively misleading.
    """
    attrs = graph.nodes[node_id]
    if not _is_code_symbol(str(attrs.get("label", ""))):
        return False
    source = str(attrs.get("source_file") or "")
    if not source:
        return False
    return _classify.classify(source).kind not in _DOCUMENT_KINDS


def _is_declaration(graph: nx.DiGraph, node_id: str) -> bool:
    """Prefer function and class nodes over the file node when attributing a commit."""
    if not _is_attributable(graph, node_id):
        return False
    label = str(graph.nodes[node_id].get("label", ""))
    return label.endswith("()") or (label[:1].isupper() and "." not in label)


def from_commits(
    root: Path,
    repo_id: str,
    graph: nx.DiGraph,
    shas: Iterable[str],
    scanner: IdScanner,
    uid_of,
    max_fanout: int = MAX_COMMIT_FANOUT,
) -> tuple[list[TraceEdge], tuple[int, int]]:
    """Tier A: commit messages that name an artifact.

    The commit tells us *which files*; the graph tells us *which symbols are in them*.
    Attribution is limited to declarations, and to commits small enough for the reference
    to mean something (see ``MAX_COMMIT_FANOUT``).
    """
    by_file = _nodes_by_file(graph)
    edges: list[TraceEdge] = []
    hits = total = 0

    for sha in shas:
        total += 1
        message = plumbing.run_git(root, "log", "-1", "--format=%B", sha, check=False).stdout
        references = scanner.find(message)
        if not references:
            continue
        hits += 1

        # --root: without it diff-tree prints nothing for a commit with no parent, so the
        # first commit of every repository contributed no evidence at all. splitlines,
        # not split: paths may contain spaces.
        changed = plumbing.run_git(
            root, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", sha,
            check=False,
        ).stdout.splitlines()
        if not changed or len(changed) > max_fanout:
            continue

        for ref in references:
            relation = IMPLEMENTS if ref.asserted else REFERENCES
            confidence = 1.0 if ref.asserted else 0.6
            for rel_path in changed:
                normalised = rel_path.replace("\\", "/")
                is_test = _classify.is_test_path(normalised)
                for node_id in by_file.get(normalised, []):
                    if not _is_declaration(graph, node_id):
                        continue
                    uid = uid_of(node_id)
                    if uid is None:
                        continue
                    edges.append(
                        TraceEdge(
                            src_uid=uid,
                            dst_uid=artifact_uid(repo_id, ref.artifact_id),
                            relation=COVERS if is_test else relation,
                            tier="A",
                            confidence=confidence,
                            evidence=f"commit {sha[:8]}: {ref.evidence}",
                            first_seen_sha=sha,
                        )
                    )
    return edges, (hits, total)


def from_docs(
    repo_id: str,
    graph: nx.DiGraph,
    docs: dict[str, str],
    scanner: IdScanner,
    uid_of,
) -> list[TraceEdge]:
    """Tier A: an artifact id written into a docstring, comment or test name.

    The strongest signal available, because it sits on the symbol itself rather than
    being inferred from a commit's file list.
    """
    edges: list[TraceEdge] = []
    for node_id, attrs in graph.nodes(data=True):
        if not _is_attributable(graph, str(node_id)):
            continue
        label = str(attrs.get("label", ""))
        source = str(attrs.get("source_file") or "")
        text = f"{label} {docs.get(str(node_id), '')}"
        references = scanner.find(text)
        if not references:
            continue
        uid = uid_of(str(node_id))
        if uid is None:
            continue
        is_test = _classify.is_test_path(source)
        for ref in references:
            edges.append(
                TraceEdge(
                    src_uid=uid,
                    dst_uid=artifact_uid(repo_id, ref.artifact_id),
                    relation=COVERS if is_test else IMPLEMENTS,
                    tier="A",
                    confidence=1.0,
                    evidence=f"{source}: {ref.evidence}",
                )
            )
    return edges


def tests_cover_code(graph: nx.DiGraph, uid_of) -> list[TraceEdge]:
    """Tier B: a test that calls a function covers it.

    Purely structural -- the call edge is already in the graph from AST extraction, and
    the test/non-test split is a path convention. No inference, no scoring.
    """
    edges: list[TraceEdge] = []
    for src, dst, attrs in graph.edges(data=True):
        if attrs.get("relation") not in ("calls", "instantiates", "references"):
            continue
        src_file = str(graph.nodes[src].get("source_file") or "")
        dst_file = str(graph.nodes[dst].get("source_file") or "")
        if not src_file or not dst_file:
            continue
        if not _classify.is_test_path(src_file) or _classify.is_test_path(dst_file):
            continue

        src_uid, dst_uid = uid_of(str(src)), uid_of(str(dst))
        if src_uid is None or dst_uid is None:
            continue
        edges.append(
            TraceEdge(
                src_uid=src_uid,
                dst_uid=dst_uid,
                relation=COVERS,
                tier="B",
                confidence=1.0,
                evidence=(
                    f"{graph.nodes[src].get('label')} ({src_file}) "
                    f"{attrs.get('relation')} {graph.nodes[dst].get('label')} ({dst_file})"
                ),
            )
        )
    return edges


def adr_mentions_code(
    root: Path, repo_id: str, artifacts: Iterable[Artifact], graph: nx.DiGraph, uid_of
) -> list[TraceEdge]:
    """Tier B: an ADR that names a source path decides that code.

    The path is quoted from the document, so the reader can check it. Only paths that
    actually exist in the graph produce an edge -- a stale path in an old ADR is simply
    dropped rather than becoming a dangling claim.
    """
    by_file = _nodes_by_file(graph)
    edges: list[TraceEdge] = []
    for artifact in artifacts:
        if artifact.kind != "adr" or not artifact.source_file:
            continue
        try:
            text = (Path(root) / artifact.source_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for known_path in by_file:
            if known_path in text:
                for node_id in by_file[known_path]:
                    uid = uid_of(node_id)
                    if uid is None:
                        continue
                    edges.append(
                        TraceEdge(
                            src_uid=artifact_uid(repo_id, artifact.artifact_id),
                            dst_uid=uid,
                            relation=DECIDES,
                            tier="B",
                            confidence=0.9,
                            evidence=f"{artifact.source_file} names {known_path}",
                        )
                    )
    return edges


def transitive_test_coverage(edges: list[TraceEdge]) -> list[TraceEdge]:
    """Compose "test covers code" with "code implements requirement".

    Most teams tag requirements on the *implementation* and never on the test, so a
    requirement whose code is thoroughly tested still reads as untested. That is a false
    alarm in the one report people act on, and it trains them to ignore it.

    This is composition of two facts already established, not a new guess: the covers
    edge came from an AST call edge, the implements edge from an explicit reference.
    Confidence is nonetheless below either input, because a test exercising one function
    of a requirement is weaker evidence than a test that names the requirement -- and the
    evidence string shows both hops so a reader can judge for themselves.
    """
    implements_by_code: dict[str, list[TraceEdge]] = {}
    for edge in edges:
        if edge.relation == IMPLEMENTS and edge.dst_uid.startswith("art:"):
            implements_by_code.setdefault(edge.src_uid, []).append(edge)

    derived: list[TraceEdge] = []
    for edge in edges:
        if edge.relation != COVERS or edge.dst_uid.startswith("art:"):
            continue
        for implements in implements_by_code.get(edge.dst_uid, []):
            derived.append(
                TraceEdge(
                    src_uid=edge.src_uid,
                    dst_uid=implements.dst_uid,
                    relation=COVERS,
                    tier="B",
                    confidence=0.75,
                    evidence=(
                        f"transitive: test covers code that implements it. "
                        f"[{edge.evidence[:70]}] + [{implements.evidence[:70]}]"
                    ),
                )
            )
    return derived


def build(
    root: Path,
    repo_id: str,
    graph: nx.DiGraph,
    docs: dict[str, str],
    tracked_files: Iterable[str],
    shas: Iterable[str],
    uid_of,
    prefixes: Iterable[str] = DEFAULT_PREFIXES,
    max_commit_fanout: int = MAX_COMMIT_FANOUT,
) -> TraceResult:
    """Build the whole traceability layer for one repo.

    `uid_of(graphify_id) -> stable_uid | None` comes from the identity table, so trace
    edges survive renames for free.
    """
    scanner = IdScanner(prefixes)
    artifacts = discover_artifacts(root, tracked_files, scanner)

    edges: list[TraceEdge] = []
    edges += from_docs(repo_id, graph, docs, scanner, uid_of)
    commit_edges, coverage = from_commits(
        root, repo_id, graph, shas, scanner, uid_of, max_commit_fanout
    )
    edges += commit_edges
    edges += tests_cover_code(graph, uid_of)
    edges += adr_mentions_code(root, repo_id, artifacts, graph, uid_of)
    # Derived last, so it composes over everything the direct passes found.
    edges += transitive_test_coverage(edges)

    # Deduplicate on the primary key, keeping the most confident sighting of each.
    best: dict[tuple[str, str, str], TraceEdge] = {}
    for edge in edges:
        key = (edge.src_uid, edge.dst_uid, edge.relation)
        current = best.get(key)
        if current is None or edge.confidence > current.confidence:
            best[key] = edge

    return TraceResult(artifacts=artifacts, edges=list(best.values()), commit_coverage=coverage)
