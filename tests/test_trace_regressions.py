"""Regressions found by the M3-B walkthrough, where REQ-1 silently produced no trace edge.

Two independent bugs, each of which the M2 fixture happened to avoid:

* a declaration on line 1 of its file was treated as the file node and lost its
  docstring -- and with it the requirement id written there;
* ``git diff-tree`` without ``--root`` lists nothing for a root commit, so the first
  commit of every repository contributed no commit-message evidence.
"""

from __future__ import annotations

import networkx as nx
import pytest

from gitlas import doctext
from gitlas.artifacts import trace
from gitlas.artifacts.ids import IdScanner
from gitlas.retrieve.pack import render_freshness
from tests.conftest import Repo


def test_a_declaration_on_line_one_keeps_its_docstring(tmp_path):
    (tmp_path / "m.py").write_text(
        'def validate_token(token):\n    """Implements REQ-1."""\n    return bool(token)\n',
        encoding="utf-8",
    )
    text = doctext.for_node(tmp_path, "m.py", "L1", "validate_token()")
    assert "Implements REQ-1" in text


def test_a_file_node_still_gets_the_module_docstring(tmp_path):
    (tmp_path / "m.py").write_text('"""Session handling."""\n\nX = 1\n', encoding="utf-8")
    assert "Session handling" in doctext.for_node(tmp_path, "m.py", "L1", "m.py")


def test_rationale_nodes_are_folded_into_their_declaration(tmp_path):
    """graphify's rationale_for edge says which symbol a docstring belongs to."""
    (tmp_path / "m.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    graph = nx.DiGraph()
    graph.add_node("f", label="f()", source_file="m.py", source_location="L1")
    graph.add_node("why", label="Implements REQ-9.", source_file="m.py", source_location="L2",
                   file_type="rationale")
    graph.add_edge("why", "f", relation="rationale_for")

    docs = doctext.extract_docs(tmp_path, graph)
    assert "Implements REQ-9." in docs["f"]
    assert docs["f"].count("Implements REQ-9.") == 1, "folding must not duplicate text"


def test_a_root_commit_contributes_commit_message_evidence(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        repo.git("config", key, value)
    repo.write("src/a.py", "def f():\n    return 1\n")
    sha = repo.commit("Implements REQ-7")

    graph = nx.DiGraph()
    graph.add_node("a_f", label="f()", source_file="src/a.py", source_location="L1")
    edges, (hits, total) = trace.from_commits(
        root, "r", graph, [sha], IdScanner(), lambda node: f"uid-{node}"
    )
    assert (hits, total) == (1, 1)
    assert [(e.src_uid, e.dst_uid, e.relation) for e in edges] == [
        ("uid-a_f", "art:r:REQ-7", "implements")
    ], "the only commit in a new repository is still evidence"


@pytest.mark.contract
def test_function_on_line_one_traces_end_to_end(tmp_path):
    """The exact walkthrough scenario that returned an empty trace."""
    from gitlas import sync as _sync
    from gitlas.surfaces.sdk import Gitlas

    root = tmp_path / "acme-auth"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("commit.gpgsign", "false")):
        repo.git("config", key, value)
    repo.write(
        "src/acme_auth/session.py",
        'def validate_token(token):\n    """Validate a bearer token. Implements REQ-1."""\n'
        "    return bool(token)\n",
    )
    repo.write(
        "docs/requirements/REQ-1.md",
        "---\ntype: requirement\nid: REQ-1\ntitle: Users must authenticate\n---\n# REQ-1\n",
    )
    repo.commit("REQ-1: token validation")

    g = Gitlas(tmp_path / "home")
    try:
        record = g.vault.add_repo(root)
        _sync.sync_repo(g.vault, record.repo_id)
        view = g.trace("REQ-1")
        assert any(h.label == "validate_token()" for h in view.implementations), view.render()
        assert "REQ-1" in {aid for aid, _ in g.impact("validate_token").requirements}
    finally:
        g.close()


def test_multi_repo_freshness_header_names_repos_not_a_fake_sha():
    fresh = {
        "indexed_sha": "2 repos",
        "stale": True,
        "repos": {
            "billing": "fresh at abc12345",
            "acme-auth": "STALE at def67890 (1 commit(s) behind)",
        },
    }
    line = render_freshness(fresh)
    assert line.startswith("# index: STALE across 2 repos")
    assert "acme-auth: STALE" in line and "billing" not in line
    all_fresh = {**fresh, "stale": False, "repos": {"a": "fresh at 1", "b": "fresh at 2"}}
    assert render_freshness(all_fresh) == "# index: fresh across 2 repos (all up to date)"
    single = render_freshness({"indexed_sha": "abcdef123456", "stale": False, "commits_behind": 0})
    assert single == "# index: fresh at abcdef12 (0 commit(s) behind HEAD)"
