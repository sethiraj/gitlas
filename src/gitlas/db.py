"""SQLite schema and forward-only migrations.

SQLite rather than an embedded graph database, deliberately: every graph primitive we
reuse from graphify takes a networkx graph, so moving topology into Cypher would mean
rewriting all of it. What SQLite owns here is the things a JSON graph file is bad at --
per-repo state, commit history, stable identity across renames, and a cross-repo search
index. See CONTEXT.md section 3.

WAL mode because the background refresher writes while readers are serving queries, and
a query must never block on a rebuild.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

__all__ = ["SCHEMA_VERSION", "connect", "migrate", "transaction"]

SCHEMA_VERSION = 4

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS repos (
    repo_id         TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    url             TEXT,
    root            TEXT NOT NULL,          -- absolute path to the working tree
    default_branch  TEXT,
    tracked_branch  TEXT,
    head_sha        TEXT,                   -- last observed HEAD
    indexed_sha     TEXT,                   -- commit the graph was built from
    indexed_branch  TEXT,
    indexed_at      TEXT,
    node_count      INTEGER DEFAULT 0,
    edge_count      INTEGER DEFAULT 0,
    graph_epoch     INTEGER DEFAULT 0,      -- bumped on swap; readers watch it
    state           TEXT DEFAULT 'registered',
    last_error      TEXT,
    added_at        TEXT NOT NULL
);

-- Commit history: the dimension graphify has no model for. `built_at_commit` there is
-- a single opaque string; this is the range that produced each index.
CREATE TABLE IF NOT EXISTS commits (
    repo_id      TEXT NOT NULL,
    sha          TEXT NOT NULL,
    author       TEXT,
    authored_at  TEXT,
    subject      TEXT,
    PRIMARY KEY (repo_id, sha)
);
CREATE INDEX IF NOT EXISTS ix_commits_repo_time ON commits(repo_id, authored_at DESC);

-- Blob object ids straight from git. The blob name IS the content hash, so this
-- replaces an independent hashing pass over the worktree.
CREATE TABLE IF NOT EXISTS files (
    repo_id         TEXT NOT NULL,
    path            TEXT NOT NULL,          -- repo-relative posix
    blob_oid        TEXT NOT NULL,
    last_change_sha TEXT,
    PRIMARY KEY (repo_id, path)
);

-- Identity that survives `git mv`. graphify node ids are derived from label + path, so
-- a rename necessarily changes them; stable_uid is ours and never moves.
CREATE TABLE IF NOT EXISTS node_identity (
    stable_uid        TEXT PRIMARY KEY,
    repo_id           TEXT NOT NULL,
    source_file       TEXT NOT NULL,        -- current path; rewritten by the rename pass
    label             TEXT NOT NULL,
    kind              TEXT,
    graphify_id       TEXT NOT NULL,        -- derived id; rebound after each rebuild
    first_seen_sha    TEXT NOT NULL,
    last_modified_sha TEXT,
    removed_at_sha    TEXT,                 -- soft delete, so history stays answerable
    UNIQUE (repo_id, source_file, label, kind)
);
CREATE INDEX IF NOT EXISTS ix_ni_gid ON node_identity(repo_id, graphify_id);
CREATE INDEX IF NOT EXISTS ix_ni_live ON node_identity(repo_id, removed_at_sha);

-- Traceability: requirement -> code -> test. The differentiator. Kept here and never
-- inside a repo's graph.json, so per-repo graphs stay disposable graphify artefacts.
CREATE TABLE IF NOT EXISTS trace_edges (
    src_uid    TEXT NOT NULL,
    dst_uid    TEXT NOT NULL,
    relation   TEXT NOT NULL,               -- implements | covers | decides | references
    tier       TEXT NOT NULL,               -- A explicit | B structural | C lexical | D llm
    confidence REAL NOT NULL,
    evidence   TEXT,                        -- quoted proof; an unverifiable edge is a bug
    first_seen_sha TEXT,
    PRIMARY KEY (src_uid, dst_uid, relation)
);
CREATE INDEX IF NOT EXISTS ix_trace_dst ON trace_edges(dst_uid);
CREATE INDEX IF NOT EXISTS ix_trace_tier ON trace_edges(tier);

CREATE TABLE IF NOT EXISTS xrepo_edges (
    src_repo   TEXT NOT NULL,
    src_uid    TEXT NOT NULL,
    dst_repo   TEXT NOT NULL,
    dst_uid    TEXT NOT NULL,
    relation   TEXT NOT NULL,
    tier       TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence   TEXT,
    PRIMARY KEY (src_repo, src_uid, dst_repo, dst_uid, relation)
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    repo_id TEXT,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts DESC);
"""

# v2: the prose developers already wrote. Scoring on labels and paths alone left
# every architecture question with nothing to match -- see CONTEXT.md section 5.
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS node_docs (
    repo_id     TEXT NOT NULL,
    graphify_id TEXT NOT NULL,
    doc         TEXT NOT NULL,
    PRIMARY KEY (repo_id, graphify_id)
);
"""

# v3: SDLC artifacts. Requirements, ADRs and specs are first-class rows, not code
# nodes, because they live in prose files and are addressed by id rather than by symbol.
_SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS artifacts (
    repo_id         TEXT NOT NULL,
    artifact_id     TEXT NOT NULL,          -- REQ-142, ADR-7
    kind            TEXT NOT NULL,          -- requirement | adr | design | runbook | incident
    title           TEXT,
    source_file     TEXT,
    source_location TEXT,
    PRIMARY KEY (repo_id, artifact_id)
);
CREATE INDEX IF NOT EXISTS ix_artifacts_kind ON artifacts(repo_id, kind);
"""

# Separate: FTS5 is a compile-time option and its absence must degrade, not crash.
_SCHEMA_V1_FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS node_fts USING fts5(
    stable_uid UNINDEXED,
    repo_id UNINDEXED,
    label,
    source_file,
    doc
);
"""


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """v4: ``trace_edges.repo_id``.

    Trace edges were identified only through their uids, so removing or scoping one
    repository meant scanning every edge in the vault. The column is backfilled from the
    identity table first, then from artifact uids (``art:<repo>:<id>``) on either end.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(trace_edges)")}
    if "repo_id" not in columns:
        conn.execute("ALTER TABLE trace_edges ADD COLUMN repo_id TEXT")
    for end in ("src_uid", "dst_uid"):
        conn.execute(
            f"UPDATE trace_edges SET repo_id = (SELECT n.repo_id FROM node_identity n "
            f"WHERE n.stable_uid = trace_edges.{end}) WHERE repo_id IS NULL"
        )
        conn.execute(
            f"UPDATE trace_edges SET repo_id = substr(substr({end}, 5), 1, "
            f"instr(substr({end}, 5), ':') - 1) "
            f"WHERE repo_id IS NULL AND {end} LIKE 'art:%:%'"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_trace_repo ON trace_edges(repo_id)")


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open the vault database with the pragmas this workload needs."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # A rebuild swap can briefly contend with a reader; wait rather than fail.
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def has_fts(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("SELECT 1 FROM node_fts LIMIT 1")
    except sqlite3.Error:
        return False
    return True


def migrate(conn: sqlite3.Connection) -> int:
    """Apply forward-only migrations. Returns the resulting schema version."""
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current >= SCHEMA_VERSION:
        return current

    # Deliberately NOT wrapped in `transaction()`: sqlite3.executescript() issues an
    # implicit COMMIT before it runs, which would leave our explicit BEGIN with nothing
    # to commit. Every statement here is idempotent (CREATE ... IF NOT EXISTS), so a
    # partial application is safe to re-run.
    if current < 1:
        conn.executescript(_SCHEMA_V1)
        # Built without FTS5? Retrieval falls back to LIKE scans -- slower but correct,
        # and better than refusing to open the vault at all.
        with contextlib.suppress(sqlite3.OperationalError):
            conn.executescript(_SCHEMA_V1_FTS)
    if current < 2:
        conn.executescript(_SCHEMA_V2)
    if current < 3:
        conn.executescript(_SCHEMA_V3)
    if current < 4:
        _migrate_v4(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return SCHEMA_VERSION


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit transaction. `connect` uses autocommit, so this is the only atomic unit."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
