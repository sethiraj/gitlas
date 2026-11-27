"""SDK behaviour that needs no graphify rebuild: guards, resolution, error messages."""

from __future__ import annotations

import json
from pathlib import Path

import networkx as nx
import pytest

from gitlas.graphstore import JsonGraphStore
from gitlas.refresher import Refresher
from gitlas.surfaces.sdk import Gitlas, GitlasError
from gitlas.surfaces.tools import TOOL_NAMES, make_tools
from gitlas.vault import Vault


@pytest.fixture
def g(tmp_path: Path) -> Gitlas:
    gitlas = Gitlas(tmp_path / "home")
    yield gitlas
    gitlas.close()


# ------------------------------------------------------------------- path guard


@pytest.mark.parametrize(
    "rel",
    ["../outside.txt", "../../etc/passwd", "sub/../../outside.txt", ".git/config"],
)
def test_source_paths_cannot_escape_the_repository(tmp_path, rel):
    """Refs come from an agent, whose input may come from text planted in the repo."""
    root = tmp_path / "repo"
    (root / "sub").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("secret", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    assert Gitlas._safe_path(root, rel) is None


def test_absolute_paths_are_refused(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    target = tmp_path / "abs.txt"
    target.write_text("x", encoding="utf-8")
    assert Gitlas._safe_path(root, str(target)) is None


def test_a_file_inside_the_repository_is_allowed(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert Gitlas._safe_path(root, "src/a.py") == (root / "src" / "a.py").resolve()


# ------------------------------------------------------------------- windows


def test_python_declaration_window_stops_at_the_next_declaration(tmp_path):
    """Returning only the function asked for is the point of the tool."""
    path = tmp_path / "m.py"
    path.write_text(
        "import os\n\n\n"
        "def first():\n"
        "    value = 1\n"
        "\n"
        "    return value\n\n\n"
        "def second():\n"
        "    return 2\n",
        encoding="utf-8",
    )
    snip = Gitlas._window("first", "m.py", path, 4, 80, 0)
    assert "def first" in snip.text
    assert "return value" in snip.text
    assert "def second" not in snip.text


def test_window_respects_max_lines(tmp_path):
    path = tmp_path / "big.txt"
    path.write_text("\n".join(f"line {i}" for i in range(1, 501)), encoding="utf-8")
    snip = Gitlas._window("big", "big.txt", path, 100, 10, 2)
    assert snip.start == 98
    assert snip.end == 109


# ------------------------------------------------------------------- errors


def test_empty_vault_gives_an_actionable_error(g):
    with pytest.raises(GitlasError, match="gitlas add"):
        g.pack("anything")


def test_tools_return_errors_as_text_rather_than_raising(g):
    """An agent can act on a sentence; a raised exception aborts some framework loops."""
    tools = {fn.__name__: fn for fn in make_tools(g)}
    assert set(tools) == set(TOOL_NAMES)
    assert tools["gitlas_pack"]("anything").startswith("error:")
    assert "no repositories registered" in tools["gitlas_repos"]()


def test_tool_descriptions_are_present_short_and_single_line():
    """Descriptions are re-sent every turn; bloat here is a per-conversation tax.

    Docstrings are wrapped for readability, so what reaches a client must have that
    indentation collapsed -- otherwise every turn pays for whitespace.
    """
    from gitlas.surfaces.tools import describe

    for fn in make_tools(Gitlas.__new__(Gitlas)):
        text = describe(fn)
        assert text and len(text) < 400, fn.__name__
        assert "\n" not in text and "  " not in text, fn.__name__


# ------------------------------------------------------------------- store epochs


def _write_graph(path: Path, labels: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"nodes": [{"id": x, "label": x} for x in labels], "links": []}),
        encoding="utf-8",
    )


def test_store_tracks_epochs_and_forgets_evicted_ones(tmp_path):
    store = JsonGraphStore(lambda r, b: tmp_path / r / b / "graph.json", capacity=1)
    store.swap("a", "main", nx.DiGraph(), epoch=3)
    assert store.epoch("a", "main") == 3
    store.swap("b", "main", nx.DiGraph(), epoch=7)
    assert store.epoch("a", "main") is None, "an evicted graph's epoch must not linger"


def test_refresher_reloads_a_graph_rebuilt_by_another_process(tmp_path, repo):
    """The stale-server bug: a build finished elsewhere must reach the shared store."""
    g = Gitlas(tmp_path / "home")
    try:
        record = g.vault.add_repo(repo.root)
        graph_path = g.settings.graph_dir(record.repo_id, "main") / "graph.json"
        _write_graph(graph_path, ["old_symbol"])
        g.vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")

        assert "old_symbol" in g.store.get(record.repo_id, "main")

        # Another process rebuilds: new file, new epoch, written through its own vault.
        _write_graph(graph_path, ["new_symbol"])
        with Vault(g.settings) as other:
            other.mark_indexed(record.repo_id, sha=repo.head, branch="main")

        stale = g.store.get(record.repo_id, "main")
        assert "old_symbol" in stale, "the read path itself must never reload"

        Refresher(g.settings, backstop=3600, store=g.store).run_once(g.vault)
        fresh = g.store.get(record.repo_id, "main")
        assert "new_symbol" in fresh and "old_symbol" not in fresh
        assert g.store.epoch(record.repo_id, "main") == g.vault.get_repo(record.repo_id).graph_epoch
    finally:
        g.close()
