"""M1 acceptance: the three claims that have to hold end to end.

1. ``git mv`` preserves stable identity through a real graphify rebuild.
2. Switching branches costs a delta, not the destructive full rebuild graphify's own
   post-checkout hook performs.
3. A query issued while a rebuild is running returns immediately, and says it is stale.

Marked ``contract`` because each one drives the installed graphify.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from gitlas import sync as _sync
from gitlas.config import Settings
from gitlas.vault import Vault

pytestmark = pytest.mark.contract


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(Settings.resolve(tmp_path / "home"))


def _uids(vault: Vault, repo_id: str) -> dict[str, str]:
    rows = vault.conn.execute(
        "SELECT label, source_file, stable_uid FROM node_identity "
        "WHERE repo_id = ? AND removed_at_sha IS NULL",
        (repo_id,),
    ).fetchall()
    return {f"{r['source_file']}::{r['label']}": r["stable_uid"] for r in rows}


def test_git_mv_preserves_stable_identity_through_a_real_rebuild(vault, repo):
    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)

    before = _uids(vault, record.repo_id)
    original = before.get("src/auth/session.py::validate_token()")
    assert original, f"expected validate_token() to be tracked, saw {sorted(before)}"

    repo.git("mv", "src/auth/session.py", "src/auth/tokens.py")
    repo.commit("move session to tokens")
    result = _sync.sync_repo(vault, record.repo_id)

    assert result.renames_carried > 0, "identity rows should have followed the rename"

    after = _uids(vault, record.repo_id)
    moved = after.get("src/auth/tokens.py::validate_token()")
    assert moved, f"validate_token() lost after the move; have {sorted(after)}"
    assert moved == original, "the same function must keep the same stable_uid across git mv"
    assert "src/auth/session.py::validate_token()" not in after

    row = vault.conn.execute(
        "SELECT first_seen_sha, last_modified_sha FROM node_identity WHERE stable_uid = ?",
        (original,),
    ).fetchone()
    assert row["first_seen_sha"] != row["last_modified_sha"], (
        "first_seen must still point at the original commit, not be reset by the move"
    )


def test_branch_switch_seeds_from_the_indexed_branch_instead_of_rebuilding(vault, repo):
    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)

    main_graph = vault.settings.graph_dir(record.repo_id, "main") / "graph.json"
    assert main_graph.exists()

    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/feature.py", "def feature_entrypoint():\n    return 42\n")
    repo.commit("one file on a feature branch")

    result = _sync.sync_repo(vault, record.repo_id)

    assert result.seeded_from == "main", (
        f"a new branch should be seeded from the indexed one, got {result.seeded_from!r}"
    )
    assert result.files_rebuilt == 1, (
        f"a one-file branch must cost one file of extraction, not a full rebuild "
        f"(files_rebuilt={result.files_rebuilt})"
    )

    feature_graph = vault.settings.graph_dir(record.repo_id, "feature") / "graph.json"
    assert feature_graph.exists()
    assert feature_graph != main_graph

    labels = {
        n.get("label")
        for n in __import__("json").loads(feature_graph.read_text(encoding="utf-8"))["nodes"]
    }
    assert "feature_entrypoint()" in labels
    assert "charge()" in labels, "the seeded content must carry over, not be lost"


def test_the_ast_cache_is_carried_across_branches(vault, repo):
    """Copying the content-addressed cache is what makes branch seeding cheap."""
    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)

    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/feature.py", "def g():\n    return 1\n")
    repo.commit("feature")
    _sync.sync_repo(vault, record.repo_id)

    feature_dir = vault.settings.graph_dir(record.repo_id, "feature")
    assert (feature_dir / "cache").exists(), (
        "the AST cache should have been copied; without it the seeded branch re-extracts "
        "every file it touches"
    )


def test_a_query_during_a_rebuild_returns_immediately_and_reports_staleness(vault, repo):
    """Invariant 1, measured rather than asserted by inspection."""
    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)

    # Warm the resident graph so the read path has something to serve.
    assert vault.get_graph(record.repo_id, "main") is not None

    for i in range(6):
        repo.write(f"src/extra_{i}.py", f"def fn_{i}():\n    return {i}\n")
    repo.commit("a batch of work to rebuild")

    latencies: list[float] = []
    stale_seen: list[bool] = []
    stop = threading.Event()

    def poll() -> None:
        # A separate Vault: sqlite connections belong to the thread that made them.
        with Vault(vault.settings) as reader:
            while not stop.is_set():
                started = time.perf_counter()
                graph = reader.store.get(record.repo_id, "main")
                fresh = reader.freshness(record.repo_id, count_pending=False)
                latencies.append(time.perf_counter() - started)
                stale_seen.append(fresh.stale)
                assert graph is not None, "a reader must never be handed nothing mid-rebuild"
                time.sleep(0.01)

    reader_thread = threading.Thread(target=poll, daemon=True)
    reader_thread.start()
    try:
        _sync.sync_repo(vault, record.repo_id)
    finally:
        stop.set()
        reader_thread.join(timeout=5)

    assert latencies, "the reader never ran"
    worst = max(latencies)
    assert worst < 1.0, (
        f"a query blocked for {worst:.2f}s during a rebuild; the read path must never wait"
    )
    assert any(stale_seen), "readers should have observed the stale window and been told so"


def test_freshness_clears_after_the_refresher_catches_up(vault, repo):
    from gitlas.refresher import Refresher

    record = vault.add_repo(repo.root)
    _sync.sync_repo(vault, record.repo_id)

    repo.write("src/late.py", "def late():\n    return 1\n")
    repo.commit("later work")
    assert vault.freshness(record.repo_id).stale

    Refresher(vault.settings, backstop=0.0).run_once(vault)
    assert not vault.freshness(record.repo_id).stale
