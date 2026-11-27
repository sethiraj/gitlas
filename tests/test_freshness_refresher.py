"""Freshness reporting, the graph store, hooks and the refresher.

Together these are invariant 1 ("a query never blocks on a reindex") and invariant 3
("every response carries freshness"). Both are properties of the system rather than of
any one function, so they are tested from the outside.
"""

from __future__ import annotations

import json
from pathlib import Path

import networkx as nx
import pytest

from gitlas import freshness as _freshness
from gitlas import hooks as _hooks
from gitlas.config import Settings
from gitlas.graphstore import JsonGraphStore
from gitlas.refresher import Refresher, drain_queue
from gitlas.vault import Vault


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(Settings.resolve(tmp_path / "home"))


# ------------------------------------------------------------------------- freshness


def test_never_indexed_reads_as_stale(vault, repo):
    record = vault.add_repo(repo.root)
    fresh = _freshness.for_repo(record)
    assert fresh.stale
    assert fresh.indexed_sha is None
    assert fresh.summary() == "not indexed"


def test_fresh_when_indexed_at_head(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    fresh = _freshness.for_repo(vault.get_repo(record.repo_id))
    assert not fresh.stale
    assert fresh.commits_behind == 0
    assert "fresh at" in fresh.summary()


def test_commits_behind_is_counted_not_guessed(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    for i in range(3):
        repo.write(f"f{i}.py", f"X = {i}\n")
        repo.commit(f"c{i}")

    fresh = _freshness.for_repo(vault.refresh_head(record.repo_id))
    assert fresh.commits_behind == 3
    assert fresh.stale
    assert "3 commit(s) behind" in fresh.summary()


def test_uncommitted_edits_count_as_stale(vault, repo):
    """The graph does not describe the working tree, even at the right commit."""
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha=repo.head, branch="main")
    repo.write("src/auth/session.py", "def validate_token(t):\n    return True\n")

    fresh = _freshness.for_repo(vault.get_repo(record.repo_id))
    assert fresh.dirty and fresh.stale
    assert fresh.files_pending == 1
    assert fresh.commits_behind == 0


def test_freshness_survives_a_vanished_indexed_commit(vault, repo):
    record = vault.add_repo(repo.root)
    vault.mark_indexed(record.repo_id, sha="0" * 40, branch="main")
    fresh = _freshness.for_repo(vault.refresh_head(record.repo_id))
    assert fresh.commits_behind == 0  # unknowable, must not raise
    assert fresh.stale


# ----------------------------------------------------------------------- graph store


def _store(tmp_path: Path, graphs: dict[tuple[str, str], nx.DiGraph]) -> JsonGraphStore:
    def resolve(repo_id: str, branch: str) -> Path:
        path = tmp_path / repo_id / branch / "graph.json"
        graph = graphs.get((repo_id, branch))
        if graph is not None and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "nodes": [{"id": n, **d} for n, d in graph.nodes(data=True)],
                        "links": [],
                    }
                ),
                encoding="utf-8",
            )
        return path

    return JsonGraphStore(resolve)


def test_store_loads_on_first_touch_and_caches(tmp_path):
    g = nx.DiGraph()
    g.add_node("a", label="f()")
    store = _store(tmp_path, {("r", "main"): g})

    first = store.get("r", "main")
    assert first is not None
    assert store.get("r", "main") is first, "second call must not re-parse"


def test_store_returns_none_for_an_unbuilt_graph(tmp_path):
    assert _store(tmp_path, {}).get("r", "main") is None


def test_swap_publishes_without_disturbing_an_existing_reader(tmp_path):
    """The mechanic behind serve-stale-then-swap."""
    old = nx.DiGraph()
    old.add_node("old")
    store = _store(tmp_path, {})
    store.swap("r", "main", old)

    held = store.get("r", "main")  # a reader takes a reference
    new = nx.DiGraph()
    new.add_node("new")
    store.swap("r", "main", new)

    assert "old" in held, "the in-flight reader's graph must not mutate underneath it"
    assert "new" in store.get("r", "main")


def test_store_evicts_least_recently_used(tmp_path):
    store = _store(tmp_path, {})
    store._capacity = 2
    for name in ("a", "b", "c"):
        g = nx.DiGraph()
        g.add_node(name)
        store.swap("r", name, g)
    assert len(store.resident) == 2
    assert ("r", "a") not in store.resident


# ----------------------------------------------------------------------------- hooks


def test_hook_install_is_queue_only_and_idempotent(vault, repo):
    record = vault.add_repo(repo.root)
    names = _hooks.install(vault.settings, record.repo_id, repo.root)
    assert "post-commit" in names

    body = (repo.root / ".git/hooks/post-commit").read_text(encoding="utf-8")
    assert "gitlas" in body
    # The hook must not index anything -- that is the entire point.
    assert "rebuild" not in body.lower()
    assert "gitlas sync" not in body

    _hooks.install(vault.settings, record.repo_id, repo.root)
    again = (repo.root / ".git/hooks/post-commit").read_text(encoding="utf-8")
    assert again.count("gitlas hook") == 2, "install must replace its block, not stack copies"


def test_hook_chains_with_an_existing_hook_and_unchains_cleanly(vault, repo):
    """graphify writes to the same file; clobbering it would break the user's setup."""
    hooks_dir = repo.root / ".git/hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    existing = hooks_dir / "post-commit"
    existing.write_text("#!/bin/sh\necho graphify-was-here\n", encoding="utf-8")

    record = vault.add_repo(repo.root)
    _hooks.install(vault.settings, record.repo_id, repo.root)
    body = existing.read_text(encoding="utf-8")
    assert "graphify-was-here" in body, "we must not clobber another tool's hook"
    assert "gitlas" in body

    _hooks.uninstall(repo.root)
    after = existing.read_text(encoding="utf-8")
    assert "graphify-was-here" in after, "uninstall must leave other content intact"
    assert "gitlas" not in after


def test_hook_status_reports_installation(vault, repo):
    record = vault.add_repo(repo.root)
    assert not any(s.installed for s in _hooks.status(repo.root))
    _hooks.install(vault.settings, record.repo_id, repo.root)
    assert all(s.installed for s in _hooks.status(repo.root))


def test_a_real_commit_enqueues_the_repo(vault, repo):
    """End to end: git fires the hook, the hook writes a line, the refresher reads it."""
    record = vault.add_repo(repo.root)
    _hooks.install(vault.settings, record.repo_id, repo.root)

    repo.write("hooked.py", "X = 1\n")
    repo.commit("trigger the hook")

    queued = drain_queue(vault.settings.queue_path)
    assert queued == [record.repo_id]
    assert drain_queue(vault.settings.queue_path) == [], "draining must consume the queue"


# ------------------------------------------------------------------------- refresher


def test_drain_queue_tolerates_junk(tmp_path):
    path = tmp_path / "queue.jsonl"
    path.write_text('{"repo":"a"}\nnot json\n\n{"nope":1}\n{"repo":"b"}\n', encoding="utf-8")
    assert drain_queue(path) == ["a", "b"]


def test_drain_queue_on_a_missing_file_is_empty(tmp_path):
    assert drain_queue(tmp_path / "absent.jsonl") == []


def test_refresher_tick_syncs_a_stale_repo(vault, repo):
    record = vault.add_repo(repo.root)
    refresher = Refresher(vault.settings, interval=0.01, backstop=0.0)

    results = refresher.run_once(vault)
    assert [r.repo_id for r in results] == [record.repo_id]
    assert vault.get_repo(record.repo_id).indexed_sha == repo.head

    # Nothing changed since, so the next tick must do no work.
    assert refresher.run_once(vault) == []


def test_refresher_survives_a_broken_repo(vault, repo, tmp_path):
    """One bad repo must not stall the others."""
    good = vault.add_repo(repo.root)
    vault.conn.execute(
        "INSERT INTO repos (repo_id, name, root, added_at) VALUES ('broken','broken',?,'now')",
        (str(tmp_path / "gone"),),
    )

    refresher = Refresher(vault.settings, backstop=0.0)
    results = refresher.run_once(vault)
    assert good.repo_id in {r.repo_id for r in results}


def test_refresher_thread_starts_and_stops(vault, repo):
    vault.add_repo(repo.root)
    refresher = Refresher(vault.settings, interval=0.05, backstop=0.0)
    with refresher:
        deadline = 5.0
        step = 0.05
        waited = 0.0
        while refresher.stats.ticks == 0 and waited < deadline:
            import time

            time.sleep(step)
            waited += step
    assert refresher.stats.ticks > 0
    assert refresher._thread is None
