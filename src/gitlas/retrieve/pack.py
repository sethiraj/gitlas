"""Question in, bounded context pack out.

Two things here differ from graphify's own renderer, and both are deliberate.

*Real token counting.* Budgets are enforced against an actual tokeniser, not a
characters-divided-by-three estimate, and the pack reports which counter produced the
number (see ``gitlas.tokens``).

*Hub-aware ordering.* Ranking purely by degree hands the budget to whatever is most
connected, so a question about authentication returns a census of everything that touches
``utils``. Scoring by ``relevance / log(2 + degree)`` keeps well-connected nodes visible
without letting them crowd out the specific ones that answer the question.

This is the M0 version: lexical scoring, no cross-repo, no traceability. It exists so the
end-to-end path is real and measurable before the interesting parts are built on it.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gitlas import tokens as _tokens
from gitlas.compat import adapter
from gitlas.settings import RetrievalConfig

__all__ = ["ContextPack", "NodeRef", "build_pack", "load_graph"]

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+")

#: Words that match half the graph and rank nothing. "code", "file" and "function" are
#: in here because they appear in almost every question about a codebase and in a large
#: share of node labels, so they add noise to every score without separating anything.
_STOPWORDS = frozenset(
    """
    a an the and or of in on to for with is are was were be been being do does did
    how what where which who why when this that these those it its from by as at
    we you i me my our your work works working use used using
    code file files function functions happen happens
    """.split()
)


def _stems(word: str) -> list[str]:
    """Candidate stems for a word, including the silent-``e`` restoration.

    This is not linguistic sophistication, it is the difference between working and not.
    The first realistic query tried against this module -- "how are tokens validated"
    against a graph containing ``validate_token()`` -- returned zero nodes, because
    "tokens" != "token" and "validated" != "validate". Questions are asked in prose;
    code is named in stems.

    Both ``charg`` and ``charge`` are emitted for "charging", because English drops the
    ``e`` before ``-ing``/``-ed`` and a bare suffix strip would otherwise miss the very
    symbol being asked about.
    """
    for suffix, keep in (("ing", 4), ("ed", 4), ("es", 4), ("s", 3)):
        if len(word) > keep and word.endswith(suffix) and not word.endswith("ss"):
            base = word[: -len(suffix)]
            return [base] if base.endswith("e") else [base, base + "e"]
    return [word]


def tokenize(text: str) -> list[str]:
    """Identifier-aware tokenisation: ``validateToken`` -> ``validate``, ``token``.

    Without the camel/snake split, a question phrased in prose never matches a symbol
    named in code, which is most of the queries that matter. Both the surface form and
    its stem are emitted, so an exact match still outranks an inflected one.
    """
    out: list[str] = []
    for word in _WORD.findall(text or ""):
        lowered = word.lower()
        parts = [p.lower() for p in _CAMEL.findall(word)] or [lowered]
        out.append(lowered)
        if len(parts) > 1:
            out.extend(parts)
        for part in [lowered, *parts]:
            out.extend(_stems(part))
    return [t for t in out if len(t) > 1 and t not in _STOPWORDS]


@dataclass(frozen=True)
class NodeRef:
    handle: str  # short id used inside the pack, e.g. "n3"
    node_id: str
    label: str
    source_file: str | None
    source_location: str | None
    score: float = 0.0


@dataclass
class ContextPack:
    question: str
    text: str
    refs: list[NodeRef] = field(default_factory=list)
    token_count: int = 0
    token_exact: bool = True
    truncated: bool = False
    freshness: dict[str, Any] = field(default_factory=dict)

    def render(self) -> str:
        """The full pack, header included, as the agent receives it."""
        head = [f"# context for: {self.question}"]
        if self.freshness:
            head.append(render_freshness(self.freshness))
        approx = "" if self.token_exact else " (estimated)"
        head.append(f"# {len(self.refs)} nodes, ~{self.token_count} tokens{approx}")
        if self.truncated:
            head.append("# TRUNCATED by budget - narrow the question or raise budget_tokens")
        return "\n".join(head) + "\n\n" + self.text


def render_freshness(fresh: dict[str, Any]) -> str:
    """The one-line index header every answer carries (CONTEXT.md invariant 3)."""
    state = "STALE" if fresh.get("stale") else "fresh"
    repos = fresh.get("repos")
    if isinstance(repos, dict) and repos:
        behind = [f"{r}: {s}" for r, s in sorted(repos.items()) if not s.startswith("fresh")]
        detail = "; ".join(behind) if behind else "all up to date"
        return f"# index: {state} across {len(repos)} repos ({detail})"
    return (
        f"# index: {state} at {str(fresh.get('indexed_sha') or '?')[:8]} "
        f"({fresh.get('commits_behind', 0)} commit(s) behind HEAD)"
    )


def load_graph(graph_path: Path):
    """Load a graphify graph.json into a networkx DiGraph."""
    import networkx as nx

    data = json.loads(Path(graph_path).read_text(encoding="utf-8"))
    graph = nx.DiGraph()
    for node in data.get("nodes", []):
        node_id = node.get("id")
        if node_id is not None:
            graph.add_node(node_id, **node)
    # graphify writes edges under "links"; tolerate the older "edges" key.
    for link in data.get("links", data.get("edges", [])):
        src, dst = link.get("source"), link.get("target")
        if src is not None and dst is not None:
            attrs = {k: v for k, v in link.items() if k not in ("source", "target")}
            graph.add_edge(src, dst, **attrs)
    graph.graph.update({k: v for k, v in data.items() if k not in ("nodes", "links", "edges")})
    return graph


#: Field weights. Labels are the strongest signal and doc prose the weakest, because a
#: docstring is long and will incidentally contain common words; without the discount a
#: chatty module outranks the function actually named in the question. Ordering these
#: wrongly is the classic way to poison a ranker.
#: Values live in ``gitlas.settings.RetrievalConfig``; these names remain for readers.
_DEFAULTS = RetrievalConfig()
_W_LABEL = _DEFAULTS.w_label
_W_PATH = _DEFAULTS.w_path
_W_DOC = _DEFAULTS.w_doc

#: How relevant a two-hop node must be, relative to the best match, to be worth its
#: tokens. Chosen from a measured knee, not by taste: on the 24-task suite, 0.00 gives
#: 79% recall at 1.2x, 0.02 gives 77% at 3.1x, and 0.05 gives 74% at 3.9x. Only 0.00 and
#: 0.02 hold direct-question recall at 100%; beyond that the ratio is bought with
#: accuracy, which is the exact trade this project exists to refuse.
#: Tuned against one small suite -- revisit on a larger one before trusting it.
_FAR_SCORE_FRACTION = _DEFAULTS.far_score_fraction


def _idf(graph, docs: dict[str, str] | None) -> dict[str, float]:
    """Inverse document frequency over labels, paths and doc text."""
    df: Counter[str] = Counter()
    for node_id, data in graph.nodes(data=True):
        text = f"{data.get('label', '')} {data.get('source_file', '')}"
        if docs:
            text += " " + docs.get(str(node_id), "")
        df.update(set(tokenize(text)))
    total = max(graph.number_of_nodes(), 1)
    return {term: math.log(1 + total / (1 + count)) for term, count in df.items()}


def score_nodes(
    graph,
    question: str,
    docs: dict[str, str] | None = None,
    *,
    config: RetrievalConfig | None = None,
):
    """Rank nodes against the question.

    Scoring over labels and paths alone left prose questions with nothing to match:
    "how do we know if the index is out of date" shares no token with ``for_repo()`` or
    ``freshness.py``, but overlaps heavily with that module's own opening line. `docs`
    carries the text developers already wrote (see ``gitlas.doctext``); without it this
    degrades to the old label-and-path behaviour.
    """
    terms = tokenize(question)
    if not terms:
        return []
    idf = _idf(graph, docs)
    cfg = config or _DEFAULTS
    wanted = set(terms)
    scored: list[tuple[float, str]] = []

    for node_id, data in graph.nodes(data=True):
        label = str(data.get("label", ""))
        label_terms = set(tokenize(label))
        path_terms = set(tokenize(str(data.get("source_file", ""))))
        doc_terms = set(tokenize(docs.get(str(node_id), ""))) if docs else set()
        if not (label_terms | path_terms | doc_terms) & wanted:
            continue

        score = 0.0
        for term in wanted:
            weight = idf.get(term, 1.0)
            if term in label_terms:
                score += cfg.w_label * weight
            elif term in path_terms:
                score += cfg.w_path * weight
            elif term in doc_terms:
                score += cfg.w_doc * weight
        # A label that is exactly the question is what the user asked for.
        if label.lower().strip("()") == question.lower().strip():
            score += 1000.0
        if score:
            scored.append((score, node_id))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return scored


def pick_seeds(
    scored: list[tuple[float, str]],
    max_seeds: int = _DEFAULTS.max_seeds,
    cliff: float = _DEFAULTS.seed_cliff,
) -> list[str]:
    """Top matches, cut where the score falls off a cliff."""
    if not scored:
        return []
    top = scored[0][0]
    return [nid for score, nid in scored[:max_seeds] if score >= top * cliff]


def _select(
    graph,
    visited: dict[str, int],
    seeds: list[str],
    scores: dict[str, float],
    far_fraction: float = _FAR_SCORE_FRACTION,
) -> list[str]:
    """Choose which nodes are worth including, then order them.

    A token budget is a **cap, not a target**. Measured on this project's own source,
    raising the budget from 300 to 2000 tokens bought eight points of recall for five
    times the tokens: the packer was filling the remaining space with two-hop nodes that
    matched nothing and explained nothing. Selection therefore happens before budgeting.

    What earns a place:

    * every seed -- it is what was asked about;
    * anything one hop away -- the callers and callees that give a symbol its meaning;
    * two-hop nodes only if they matched the question *strongly*. Indexing doc text
      made almost everything score something, so "matched at all" stopped discriminating
      and packs grew back; a distant node now has to clear a fraction of the best score
      to earn its tokens.

    Ordering is then relevance damped by degree, so a hub is visible without crowding
    out the specific nodes that answer the question.
    """
    seed_set = set(seeds)
    best = max(scores.values(), default=0.0)
    far_floor = best * far_fraction
    keep = [
        node_id
        for node_id, dist in visited.items()
        if node_id in seed_set or dist <= 1 or scores.get(node_id, 0.0) >= far_floor
    ]

    def key(node_id: str) -> tuple[int, int, float]:
        degree = graph.degree(node_id) if node_id in graph else 0
        relevance = scores.get(node_id, 0.0) + 1.0
        return (
            0 if node_id in seed_set else 1,
            visited.get(node_id, 99),
            -(relevance / math.log(2 + degree)),
        )

    return sorted(keep, key=key)


def build_pack(
    graph,
    question: str,
    *,
    budget_tokens: int = 2000,
    depth: int = 2,
    freshness: dict[str, Any] | None = None,
    docs: dict[str, str] | None = None,
    config: RetrievalConfig | None = None,
) -> ContextPack:
    """Assemble a pack for `question` within `budget_tokens`."""
    cfg = config or _DEFAULTS
    scored = score_nodes(graph, question, docs, config=cfg)
    seeds = pick_seeds(scored, cfg.max_seeds, cfg.seed_cliff)
    if not seeds:
        return ContextPack(
            question=question,
            text="(no nodes matched this question)",
            freshness=freshness or {},
        )

    visited, edges = adapter.bfs(graph, seeds, depth)
    scores = {nid: s for s, nid in scored}
    ordered = _select(graph, visited, seeds, scores, cfg.far_score_fraction)

    count = _tokens.counter()
    lines: list[str] = []
    refs: list[NodeRef] = []
    used = 0
    truncated = False
    handles: dict[str, str] = {}

    for node_id in ordered:
        data = graph.nodes[node_id]
        handle = f"n{len(refs) + 1}"
        label = adapter.sanitize(str(data.get("label", node_id)))
        src = data.get("source_file")
        loc = data.get("source_location")
        bits = [f"NODE {handle} {label}"]
        if src:
            bits.append(f"[src={src}{':' + str(loc) if loc else ''}]")
        line = " ".join(bits)

        cost = count(line) + 1
        if used + cost > budget_tokens:
            truncated = True
            break
        lines.append(line)
        handles[node_id] = handle
        refs.append(
            NodeRef(
                handle, node_id, label, src, str(loc) if loc else None,
                scores.get(node_id, 0.0),
            )
        )
        used += cost

    for src_id, dst_id in edges:
        if src_id not in handles or dst_id not in handles:
            continue
        attrs = graph.get_edge_data(src_id, dst_id) or {}
        rel = attrs.get("relation", "related")
        conf = attrs.get("confidence", "")
        line = (
            f"EDGE {handles[src_id]} --{rel}"
            f"{' [' + str(conf) + ']' if conf else ''}--> {handles[dst_id]}"
        )
        cost = count(line) + 1
        if used + cost > budget_tokens:
            truncated = True
            break
        lines.append(line)
        used += cost

    body = "\n".join(lines)
    measured = _tokens.count_text(body)
    return ContextPack(
        question=question,
        text=body,
        refs=refs,
        token_count=measured.tokens,
        token_exact=measured.exact,
        truncated=truncated,
        freshness=freshness or {},
    )
