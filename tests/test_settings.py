"""GitlasConfig: defaults equal the measured constants, overlays are strict, and the
values actually reach the code that uses them."""

from __future__ import annotations

import sqlite3

import pytest

from gitlas import compose as _compose
from gitlas import db as _db
from gitlas.artifacts.ids import DEFAULT_PREFIXES
from gitlas.retrieve import pack as _pack
from gitlas.scope import Scope
from gitlas.settings import ConfigError, GitlasConfig


def test_defaults_are_the_benchmarked_constants():
    cfg = GitlasConfig()
    assert (cfg.retrieval.w_label, cfg.retrieval.w_path, cfg.retrieval.w_doc) == (10.0, 2.0, 1.5)
    assert cfg.retrieval.far_score_fraction == _pack._FAR_SCORE_FRACTION == 0.02
    assert cfg.trace.prefixes == DEFAULT_PREFIXES
    assert (cfg.trace.max_commit_fanout, cfg.trace.commits_scanned) == (25, 200)
    assert (cfg.sync.escalate_ratio, cfg.sync.escalate_floor) == (0.4, 2000)
    assert (cfg.limits.min_budget, cfg.limits.max_budget, cfg.limits.max_depth) == (100, 20_000, 4)
    assert cfg.server_mode is False


def test_round_trip_through_json_shape():
    cfg = GitlasConfig.from_dict({"trace": {"prefixes": ["req", "JIRA"]}, "server_mode": True})
    assert cfg.trace.prefixes == ("REQ", "JIRA")
    assert GitlasConfig.from_dict(cfg.to_dict()) == cfg


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"retrieval": {"w_lable": 3}}, "unknown setting: retrieval.w_lable"),
        ({"limits": {"max_depth": 99}}, "max_depth"),
        ({"limits": {"max_budget": 50}}, "max_budget"),
        ({"trace": {"prefixes": []}}, "prefixes"),
        ({"trace": {"prefixes": ["RE Q"]}}, "prefixes"),
        ({"server_mode": "yes"}, "true or false"),
        ({"graph_capacity": 2.5}, "integer"),
    ],
)
def test_bad_settings_are_refused_by_name(payload, message):
    with pytest.raises(ConfigError, match=message):
        GitlasConfig.from_dict(payload)


def test_retrieval_config_changes_scoring():
    import networkx as nx

    graph = nx.DiGraph()
    graph.add_node("a", label="charge()", source_file="src/pay.py")
    graph.add_node("b", label="refund()", source_file="src/charge.py")
    base = dict((n, s) for s, n in _pack.score_nodes(graph, "charge"))
    path_heavy = GitlasConfig.from_dict({"retrieval": {"w_path": 100.0}}).retrieval
    tuned = dict((n, s) for s, n in _pack.score_nodes(graph, "charge", config=path_heavy))
    assert tuned["b"] > base.get("b", 0), "a heavier path weight must raise a path-only match"
    assert tuned["a"] == pytest.approx(base["a"]), "label-only match is unaffected"


def test_scope_permits():
    assert Scope().permits("anything") and not Scope().restricted
    s = Scope.of(["a"])
    assert s.permits("a") and not s.permits("b") and not s.permits(None)
    assert s.allow_worktree is False


def test_composite_cache_is_lru():
    cache = _compose.CompositeCache(capacity=2)
    cache.put(("a",), ("A", {}))
    cache.put(("b",), ("B", {}))
    assert cache.get(("a",))[0] == "A"  # touch a; b is now oldest
    cache.put(("c",), ("C", {}))
    assert cache.get(("b",)) is None and cache.get(("a",)) and cache.get(("c",))


def test_v4_migration_backfills_trace_edge_repo(tmp_path):
    path = tmp_path / "v.db"
    conn = _db.connect(path)
    _db.migrate(conn)
    conn.execute("PRAGMA user_version = 3")
    conn.execute("DROP INDEX IF EXISTS ix_trace_repo")
    conn.execute("ALTER TABLE trace_edges DROP COLUMN repo_id")
    conn.execute(
        "INSERT INTO node_identity (stable_uid, repo_id, graphify_id, label, source_file, "
        "first_seen_sha) "
        "VALUES ('u1', 'auth', 'g1', 'f()', 'a.py', 'abc')"
    )
    conn.execute(
        "INSERT INTO trace_edges (src_uid, dst_uid, relation, tier, confidence, evidence) "
        "VALUES ('u1', 'art:auth:REQ-1', 'implements', 'A', 1.0, 'docstring'), "
        "('t9', 'art:billing:REQ-2', 'covers', 'B', 0.9, 'test')"
    )
    conn.commit()
    conn.close()

    conn = _db.connect(path)
    _db.migrate(conn)
    rows = dict(conn.execute("SELECT src_uid, repo_id FROM trace_edges").fetchall())
    assert rows == {"u1": "auth", "t9": "billing"}
    assert conn.execute("PRAGMA user_version").fetchone()[0] == _db.SCHEMA_VERSION
    conn.close()


def test_v4_migration_is_idempotent(tmp_path):
    for _ in range(2):  # the second migrate must not re-ALTER
        conn = _db.connect(tmp_path / "v.db")
        _db.migrate(conn)
        conn.close()
    assert isinstance(conn, sqlite3.Connection)
    conn.close()
