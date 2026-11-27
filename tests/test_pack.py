"""Retrieval and packing behaviour."""

from __future__ import annotations

import networkx as nx
import pytest

from gitlas import tokens as _tokens
from gitlas.compat import vendored
from gitlas.retrieve import pack as _pack


def _graph() -> nx.DiGraph:
    g = nx.DiGraph()
    g.add_node("validate", label="validate_token()", source_file="src/auth/session.py",
               source_location="L1")
    g.add_node("login", label="login()", source_file="src/auth/session.py", source_location="L5")
    g.add_node("charge", label="charge()", source_file="src/billing/charge.py",
               source_location="L3")
    g.add_edge("login", "validate", relation="calls", confidence="EXTRACTED")
    g.add_edge("charge", "validate", relation="calls", confidence="EXTRACTED")
    return g


def test_tokenize_splits_identifiers():
    assert set(_pack.tokenize("validateToken")) >= {"validate", "token"}
    assert set(_pack.tokenize("validate_token")) >= {"validate", "token"}


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("how are tokens validated", "validate"),  # plural + past tense
        ("token validation", "validate"),
        ("charging a user", "charge"),
    ],
)
def test_prose_questions_reach_code_named_in_stems(question, expected):
    """The failure this stemmer was added for: prose questions vs stem-named symbols.

    Before stemming, "how are tokens validated" scored zero nodes against a graph
    containing validate_token(), because no surface form matched.
    """
    scored = _pack.score_nodes(_graph(), question)
    assert scored, f"{question!r} matched nothing"
    assert expected in {nid for _, nid in scored}


def test_exact_label_match_outranks_incidental_matches():
    scored = _pack.score_nodes(_graph(), "charge")
    assert scored[0][1] == "charge"


def test_pack_respects_its_budget():
    graph = _graph()
    generous = _pack.build_pack(graph, "token", budget_tokens=2000)
    tight = _pack.build_pack(graph, "token", budget_tokens=12)

    assert generous.token_count <= 2000
    assert tight.token_count <= 12
    assert tight.truncated, "a 12-token budget must report truncation, not silently overflow"
    assert len(tight.refs) < len(generous.refs)


def test_pack_reports_whether_the_count_is_measured():
    result = _pack.build_pack(_graph(), "token", budget_tokens=500)
    assert isinstance(result.token_exact, bool)
    rendered = result.render()
    # An estimated count must say so; an exact one must not claim estimation.
    assert ("(estimated)" in rendered) is (not result.token_exact)


def test_pack_cites_file_and_line():
    result = _pack.build_pack(_graph(), "validate_token", budget_tokens=500)
    assert "src/auth/session.py:L1" in result.text
    assert any(r.source_file for r in result.refs)


def test_pack_emits_edges_between_included_nodes():
    result = _pack.build_pack(_graph(), "token", budget_tokens=500, depth=2)
    assert "EDGE" in result.text
    assert "--calls" in result.text


def test_unmatched_question_says_so_rather_than_guessing():
    result = _pack.build_pack(_graph(), "kubernetes ingress", budget_tokens=500)
    assert result.refs == []
    assert "no nodes matched" in result.text


def test_bfs_reports_hubs_but_does_not_expand_through_them():
    """A hub should be reachable without dragging its whole neighbourhood in."""
    g = nx.Graph()
    g.add_node("seed")
    g.add_edge("seed", "hub")
    for i in range(200):
        g.add_edge("hub", f"noise{i}")

    visited, _ = vendored.bfs(g, ["seed"], depth=3)
    assert "hub" in visited, "the hub itself is useful context"
    assert len(visited) < 50, f"expanded through the hub: pulled in {len(visited)} nodes"


def test_bfs_expands_a_seed_even_when_it_is_a_hub():
    g = nx.Graph()
    for i in range(200):
        g.add_edge("hub", f"n{i}")
    visited, _ = vendored.bfs(g, ["hub"], depth=1)
    assert len(visited) > 100, "if you asked about the hub, the hub is the subject"


def test_token_count_carries_exactness():
    count = _tokens.count_text("def validate_token(token): return bool(token)")
    assert count.tokens > 0
    assert isinstance(count.exact, bool)
    assert _tokens.count_text("").tokens == 0
