"""Behavioural contract against the *installed* graphify, whatever version that is.

These tests deliberately assert outcomes rather than signatures. A signature test tells
you that upstream moved something; only a behavioural test tells you whether it matters.
Given a release cadence of one to two days, that distinction is the difference between a
useful canary and a noisy one.

Marked ``contract`` so they can be run alone against an unpinned latest graphify:

    pytest -m contract
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gitlas.compat import adapter
from gitlas.git import changeset

pytestmark = pytest.mark.contract


def _graph(out_dir: Path) -> dict:
    gj = Path(out_dir) / "graph.json"
    assert gj.exists(), f"graphify wrote no graph.json into {out_dir}"
    return json.loads(gj.read_text(encoding="utf-8"))


def _labels(graph: dict) -> set[str]:
    return {n.get("label") for n in graph.get("nodes", [])}


def _sources(graph: dict) -> set[str]:
    return {n.get("source_file") for n in graph.get("nodes", []) if n.get("source_file")}


def test_graphify_is_resolvable():
    """If this fails, every other contract test failure is a red herring."""
    caps = adapter.capabilities()
    missing_required = [n for n, c in caps.items() if c.required and not c.ok]
    assert not missing_required, (
        f"required capabilities unresolved against graphify "
        f"{adapter.graphify_version()}: {missing_required}"
    )


def test_full_rebuild_produces_expected_graph_shape(repo, tmp_path):
    """The node/edge schema our retrieval layer depends on."""
    out = tmp_path / "out-full"
    adapter.rebuild(repo.root, out, None)
    graph = _graph(out)

    assert graph.get("nodes"), "no nodes extracted"
    # graphify writes edges under "links" (networkx node_link_data), not "edges".
    assert "links" in graph, f"expected 'links' key, got {sorted(graph)}"

    labels = _labels(graph)
    assert "validate_token()" in labels
    assert "login()" in labels
    assert "charge()" in labels

    # Every code node must carry the provenance our packs cite.
    code_nodes = [n for n in graph["nodes"] if n.get("source_file")]
    assert code_nodes, "no node carried a source_file"
    for node in code_nodes:
        assert "id" in node and "label" in node
        assert not Path(node["source_file"]).is_absolute(), (
            f"source_file must be repo-relative, got {node['source_file']!r}"
        )

    assert graph.get("built_at_commit"), "graphify should stamp the commit it built from"


def test_incremental_rebuild_keeps_untouched_nodes_and_picks_up_the_edit(repo, tmp_path):
    """The core incrementality claim.

    Re-extracting only the changed file must (a) surface its new symbol and (b) leave
    every untouched file's nodes intact. Losing (b) is the silent failure mode that makes
    an incremental graph worse than useless.
    """
    out = tmp_path / "out-inc"
    adapter.rebuild(repo.root, out, None)
    before = _graph(out)
    assert "charge()" in _labels(before)

    base = repo.head
    repo.write(
        "src/auth/session.py",
        "def validate_token(token):\n"
        "    return bool(token)\n\n\n"
        "def login(user, token):\n"
        "    return validate_token(token)\n\n\n"
        "def refresh_token(token):\n"
        "    return validate_token(token)\n",
    )
    head = repo.commit("add refresh_token")

    cs = changeset.ChangeSet(
        head=head,
        kind="fastforward",
        base=base,
        changes=changeset.between(repo.root, base, head),
    )
    rebuild_paths = cs.rebuild_paths(repo.root)
    assert len(rebuild_paths) == 1, "only one file changed"

    adapter.rebuild(repo.root, out, rebuild_paths)
    after = _graph(out)
    labels = _labels(after)

    assert "refresh_token()" in labels, "the edited file's new symbol was not picked up"
    assert "charge()" in labels, (
        "an untouched file's nodes were dropped by the incremental merge -- "
        "this is the silent data-loss failure"
    )
    assert "src/billing/charge.py" in _sources(after)


def test_deleted_file_nodes_are_pruned(repo, tmp_path):
    out = tmp_path / "out-del"
    adapter.rebuild(repo.root, out, None)
    assert "charge()" in _labels(_graph(out))

    base = repo.head
    (repo.root / "src/billing/charge.py").unlink()
    head = repo.commit("remove billing")

    cs = changeset.ChangeSet(
        head=head,
        kind="fastforward",
        base=base,
        changes=changeset.between(repo.root, base, head),
    )
    assert "src/billing/charge.py" in cs.prune_sources()

    # A deletion legitimately shrinks the graph, so graphify's shrink guard must be
    # bypassed here -- that guard exists to catch *unexplained* loss, and we can explain
    # this one.
    adapter.rebuild(repo.root, out, cs.rebuild_paths(repo.root) or None, force=True)
    after = _graph(out)
    assert "src/billing/charge.py" not in _sources(after), "deleted file's nodes survived"


def test_graphify_out_isolates_branches(repo, tmp_path):
    """Two out-dirs must yield two independent graphs.

    This is the mechanism the whole per-branch design rests on. graphify reads
    GRAPHIFY_OUT once at import time, which is why rebuild() spawns a subprocess -- if
    that ever regressed to in-process env mutation, both branches would write here to
    one directory and this test would catch it.
    """
    out_main = tmp_path / "out-main"
    adapter.rebuild(repo.root, out_main, None)

    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/feature.py", "def feature_entrypoint():\n    return 42\n")
    repo.commit("feature work")

    out_feature = tmp_path / "out-feature"
    adapter.rebuild(repo.root, out_feature, None)

    main_labels = _labels(_graph(out_main))
    feature_labels = _labels(_graph(out_feature))

    assert "feature_entrypoint()" in feature_labels
    assert "feature_entrypoint()" not in main_labels, (
        "the feature branch leaked into the main branch's graph -- GRAPHIFY_OUT "
        "isolation is broken"
    )
    assert (out_main / "graph.json").exists() and (out_feature / "graph.json").exists()


def test_rebuild_reports_a_useful_error_on_a_bad_root(tmp_path):
    """Failures must name what happened, not surface as an empty graph."""
    with pytest.raises(adapter.RebuildError) as excinfo:
        adapter.rebuild(tmp_path / "does-not-exist", tmp_path / "out-err", None)
    assert str(excinfo.value)
