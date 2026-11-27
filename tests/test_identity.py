"""Stable identity across renames, deletions and revivals."""

from __future__ import annotations

from pathlib import Path

import networkx as nx
import pytest

from gitlas import identity
from gitlas.config import Settings
from gitlas.vault import Vault


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(Settings.resolve(tmp_path / "home"))


def _graph(*specs: tuple[str, str, str]) -> nx.DiGraph:
    """specs are (node_id, label, source_file)."""
    g = nx.DiGraph()
    for node_id, label, source in specs:
        g.add_node(node_id, label=label, source_file=source, source_location="L1")
    return g


def test_new_nodes_get_a_uid_and_a_first_seen_commit(vault):
    graph = _graph(("a", "validate_token()", "src/auth.py"))
    stats = identity.reconcile(vault.conn, "r", graph, "sha1")

    assert stats.added == 1
    row = vault.conn.execute("SELECT * FROM node_identity").fetchone()
    assert row["first_seen_sha"] == "sha1"
    assert row["graphify_id"] == "a"
    assert len(row["stable_uid"]) == 32


def test_uid_survives_a_file_rename(vault):
    """The property the whole table exists for."""
    before = _graph(("auth_validate", "validate_token()", "src/auth.py"))
    identity.reconcile(vault.conn, "r", before, "sha1")
    original_uid = vault.conn.execute("SELECT stable_uid FROM node_identity").fetchone()[0]

    # git mv src/auth.py src/tokens.py -- the derived id changes with the path.
    identity.apply_renames(vault.conn, "r", [("src/auth.py", "src/tokens.py")])
    after = _graph(("tokens_validate", "validate_token()", "src/tokens.py"))
    stats = identity.reconcile(vault.conn, "r", after, "sha2")

    assert stats.added == 0, "a renamed symbol must not look new"
    assert stats.carried == 1
    rows = vault.conn.execute("SELECT * FROM node_identity").fetchall()
    assert len(rows) == 1
    assert rows[0]["stable_uid"] == original_uid
    assert rows[0]["graphify_id"] == "tokens_validate", "derived id must be rebound"
    assert rows[0]["source_file"] == "src/tokens.py"
    assert rows[0]["first_seen_sha"] == "sha1", "history must survive the move"


def test_rename_applied_after_the_rebuild_would_lose_identity(vault):
    """Documents why apply_renames runs *before* extraction.

    Reconciling first makes the moved symbol look new and the original look deleted --
    two rows, two histories, for one function that simply moved.
    """
    identity.reconcile(vault.conn, "r", _graph(("a", "f()", "old.py")), "sha1")
    identity.reconcile(vault.conn, "r", _graph(("b", "f()", "new.py")), "sha2")

    rows = vault.conn.execute("SELECT source_file, removed_at_sha FROM node_identity").fetchall()
    assert len(rows) == 2
    assert {r["source_file"] for r in rows} == {"old.py", "new.py"}


def test_disappearing_nodes_are_soft_deleted(vault):
    identity.reconcile(vault.conn, "r", _graph(("a", "f()", "x.py"), ("b", "g()", "x.py")), "sha1")
    stats = identity.reconcile(vault.conn, "r", _graph(("a", "f()", "x.py")), "sha2")

    assert stats.removed == 1
    gone = vault.conn.execute(
        "SELECT removed_at_sha FROM node_identity WHERE label = 'g()'"
    ).fetchone()
    assert gone["removed_at_sha"] == "sha2", "history must record when it vanished, not drop it"
    assert identity.live_count(vault.conn, "r") == 1


def test_restored_node_keeps_its_original_identity(vault):
    identity.reconcile(vault.conn, "r", _graph(("a", "f()", "x.py")), "sha1")
    uid = vault.conn.execute("SELECT stable_uid FROM node_identity").fetchone()[0]
    identity.reconcile(vault.conn, "r", _graph(), "sha2")  # deleted
    stats = identity.reconcile(vault.conn, "r", _graph(("a", "f()", "x.py")), "sha3")  # restored

    assert stats.revived == 1
    row = vault.conn.execute("SELECT * FROM node_identity").fetchone()
    assert row["stable_uid"] == uid
    assert row["first_seen_sha"] == "sha1", "a revert is one story, not two"
    assert row["removed_at_sha"] is None


def test_rename_onto_an_occupied_path_does_not_violate_the_key(vault):
    """git can report a rename onto a path we already have rows for."""
    identity.reconcile(
        vault.conn, "r", _graph(("a", "f()", "old.py"), ("b", "f()", "new.py")), "sha1"
    )
    identity.apply_renames(vault.conn, "r", [("old.py", "new.py")])

    rows = vault.conn.execute(
        "SELECT source_file FROM node_identity WHERE removed_at_sha IS NULL"
    ).fetchall()
    assert [r["source_file"] for r in rows] == ["new.py"]


def test_nodes_without_a_source_file_are_not_tracked(vault):
    """External library nodes have no durable location to anchor identity to."""
    g = nx.DiGraph()
    g.add_node("ext", label="requests")  # no source_file
    g.add_node("own", label="f()", source_file="x.py")
    stats = identity.reconcile(vault.conn, "r", g, "sha1")
    assert stats.added == 1


def test_uid_lookup_by_derived_id(vault):
    identity.reconcile(vault.conn, "r", _graph(("a", "f()", "x.py")), "sha1")
    uid = identity.uid_for(vault.conn, "r", "a")
    assert uid and len(uid) == 32
    assert identity.uid_for(vault.conn, "r", "nope") is None
