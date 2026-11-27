"""The vault: a registry of repos and their index state.

Repos are normally *registered in place* -- Gitlas points at a clone you already work in
and writes nothing into it except (optionally) a hook. Copying source into a vault would
double disk use and immediately go stale.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from gitlas import db as _db
from gitlas.config import Settings, slug_for_repo, slugify
from gitlas.git import plumbing
from gitlas.graphstore import JsonGraphStore
from gitlas.settings import GitlasConfig

__all__ = ["RepoRecord", "Vault", "VaultError"]


class VaultError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class RepoRecord:
    repo_id: str
    name: str
    root: Path
    url: str | None = None
    default_branch: str | None = None
    tracked_branch: str | None = None
    head_sha: str | None = None
    indexed_sha: str | None = None
    indexed_branch: str | None = None
    indexed_at: str | None = None
    node_count: int = 0
    edge_count: int = 0
    graph_epoch: int = 0
    state: str = "registered"
    last_error: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> RepoRecord:
        return cls(
            repo_id=row["repo_id"],
            name=row["name"],
            root=Path(row["root"]),
            url=row["url"],
            default_branch=row["default_branch"],
            tracked_branch=row["tracked_branch"],
            head_sha=row["head_sha"],
            indexed_sha=row["indexed_sha"],
            indexed_branch=row["indexed_branch"],
            indexed_at=row["indexed_at"],
            node_count=row["node_count"],
            edge_count=row["edge_count"],
            graph_epoch=row["graph_epoch"],
            state=row["state"],
            last_error=row["last_error"],
        )

    @property
    def is_stale(self) -> bool:
        return self.head_sha is not None and self.head_sha != self.indexed_sha


#: SQLite's bound-parameter limit is 32766 on modern builds; each chunk binds twice.
_UID_CHUNK = 500


def _delete_trace_edges_for(conn, uids: list[str]) -> None:
    """Delete trace edges touching any of `uids`, in chunks small enough to bind.

    The previous single ``IN (...)`` bound every node of a repository twice, which fails
    outright on a repository with more than ~16k nodes.
    """
    for start in range(0, len(uids), _UID_CHUNK):
        chunk = uids[start : start + _UID_CHUNK]
        marks = ",".join("?" * len(chunk))
        conn.execute(
            f"DELETE FROM trace_edges WHERE src_uid IN ({marks}) OR dst_uid IN ({marks})",
            chunk + chunk,
        )


class Vault:
    """Open or create a vault. Owns the database connection."""

    def __init__(self, settings: Settings, config: GitlasConfig | None = None) -> None:
        self.settings = settings
        self.config = config or GitlasConfig()
        self.settings.home.mkdir(parents=True, exist_ok=True)
        self.settings.repos_dir.mkdir(parents=True, exist_ok=True)
        self.conn = _db.connect(settings.db_path)
        _db.migrate(self.conn)
        self._store: JsonGraphStore | None = None

    @classmethod
    def open(cls, home: Path | str | None = None) -> Vault:
        return cls(Settings.resolve(home))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Vault:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ----------------------------------------------------------------- registration

    def add_repo(self, root: Path | str, *, name: str | None = None) -> RepoRecord:
        """Register an existing clone. Idempotent on repo_id."""
        root = Path(root).expanduser().resolve()
        if not root.is_dir():
            raise VaultError(f"not a directory: {root}")
        if not plumbing.is_repo(root):
            raise VaultError(f"not a git repository: {root}")

        url = self._origin_url(root)
        repo_id = slug_for_repo(url or str(root))
        record = RepoRecord(
            repo_id=repo_id,
            name=name or root.name,
            root=root,
            url=url,
            default_branch=plumbing.default_branch(root),
            tracked_branch=plumbing.branch(root),
            head_sha=plumbing.head_sha(root),
        )

        with _db.transaction(self.conn):
            self.conn.execute(
                """
                INSERT INTO repos (repo_id, name, url, root, default_branch,
                                   tracked_branch, head_sha, added_at, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'registered')
                ON CONFLICT(repo_id) DO UPDATE SET
                    root=excluded.root,
                    url=excluded.url,
                    default_branch=excluded.default_branch,
                    tracked_branch=excluded.tracked_branch,
                    head_sha=excluded.head_sha
                """,
                (
                    record.repo_id,
                    record.name,
                    record.url,
                    str(record.root),
                    record.default_branch,
                    record.tracked_branch,
                    record.head_sha,
                    _now(),
                ),
            )
        self.log("repo.added", record.repo_id, {"root": str(root), "url": url})
        return self.get_repo(repo_id)

    @staticmethod
    def _origin_url(root: Path) -> str | None:
        proc = plumbing.run_git(root, "remote", "get-url", "origin", check=False)
        return proc.stdout.strip() or None if proc.returncode == 0 else None

    def remove_repo(self, repo_id: str) -> None:
        """Forget a repository completely: every row derived from it, and its graphs.

        Trace edges, doc text or cross-repo links left behind would let a removed
        repository keep answering questions -- and, under access control, keep answering
        them for people who should no longer see it.
        """
        with _db.transaction(self.conn):
            uids = [
                r["stable_uid"]
                for r in self.conn.execute(
                    "SELECT stable_uid FROM node_identity WHERE repo_id = ?", (repo_id,)
                ).fetchall()
            ]
            _delete_trace_edges_for(self.conn, uids)
            self.conn.execute(
                "DELETE FROM trace_edges WHERE repo_id = ? OR src_uid LIKE ? OR dst_uid LIKE ?",
                (repo_id, f"art:{repo_id}:%", f"art:{repo_id}:%"),
            )
            self.conn.execute(
                "DELETE FROM xrepo_edges WHERE src_repo = ? OR dst_repo = ?", (repo_id, repo_id)
            )
            for table in ("repos", "commits", "files", "node_identity", "node_docs", "artifacts"):
                self.conn.execute(f"DELETE FROM {table} WHERE repo_id = ?", (repo_id,))
        if self._store is not None:
            self._store.invalidate(repo_id)
        shutil.rmtree(self.settings.repo_dir(repo_id), ignore_errors=True)

    def prune_branch_graphs(
        self, repo_id: str, *, keep: int, protect: str | None = None
    ) -> list[str]:
        """Delete all but the `keep` most recently built branch graphs of a repo.

        Per-branch graphs exist so switching branches costs a delta rather than a full
        rebuild; past a handful they are disk with no purpose. The branch being indexed
        and the branch last indexed are never pruned. Returns the removed directories.
        """
        graphs_dir = self.settings.repo_dir(repo_id) / "graphs"
        if keep <= 0 or not graphs_dir.is_dir():
            return []
        record = self.get_repo(repo_id)
        protected = {slugify(b) for b in (protect, record.indexed_branch) if b}

        def built_at(path: Path) -> float:
            graph = path / "graphify-out" / "graph.json"
            return graph.stat().st_mtime if graph.exists() else 0.0

        branch_dirs = sorted(
            (d for d in graphs_dir.iterdir() if d.is_dir()), key=built_at, reverse=True
        )
        kept = sum(1 for d in branch_dirs if d.name in protected)
        removed: list[str] = []
        for branch_dir in branch_dirs:
            if branch_dir.name in protected:
                continue
            if kept < keep:
                kept += 1
                continue
            shutil.rmtree(branch_dir, ignore_errors=True)
            removed.append(branch_dir.name)
        return removed

    # ------------------------------------------------------------------- accessors

    def get_repo(self, repo_id: str) -> RepoRecord:
        row = self.conn.execute("SELECT * FROM repos WHERE repo_id = ?", (repo_id,)).fetchone()
        if row is None:
            raise VaultError(f"unknown repo: {repo_id}")
        return RepoRecord.from_row(row)

    def list_repos(self) -> list[RepoRecord]:
        rows = self.conn.execute("SELECT * FROM repos ORDER BY name").fetchall()
        return [RepoRecord.from_row(r) for r in rows]

    def refresh_head(self, repo_id: str) -> RepoRecord:
        """Re-read HEAD from disk. Cheap; safe to call on every tick."""
        record = self.get_repo(repo_id)
        head = plumbing.head_sha(record.root)
        branch = plumbing.branch(record.root)
        with _db.transaction(self.conn):
            self.conn.execute(
                "UPDATE repos SET head_sha = ?, tracked_branch = ? WHERE repo_id = ?",
                (head, branch, repo_id),
            )
        return self.get_repo(repo_id)

    def graph_dir(self, repo: RepoRecord, branch: str | None = None) -> Path:
        return self.settings.graph_dir(repo.repo_id, branch or repo.tracked_branch or "detached")

    # ----------------------------------------------------------------- graph access

    @property
    def store(self) -> JsonGraphStore:
        """Resident graphs. Created lazily so a CLI call that never queries pays nothing."""
        if self._store is None:
            self._store = JsonGraphStore(self._graph_path, capacity=self.config.graph_capacity)
        return self._store

    def _graph_path(self, repo_id: str, branch: str) -> Path:
        return self.settings.graph_dir(repo_id, branch) / "graph.json"

    def get_graph(self, repo_id: str, branch: str | None = None):
        """The graph for a (repo, branch). Never triggers a rebuild -- invariant 1."""
        if branch is None:
            record = self.get_repo(repo_id)
            branch = record.indexed_branch or record.tracked_branch or "detached"
        return self.store.get(repo_id, branch)

    def publish_graph(self, repo_id: str, branch: str, graph) -> None:
        """Swap in a freshly built graph. Readers holding the old object are undisturbed.

        Stamped with the repo's current build epoch, so a store shared with a long-lived
        server knows exactly which build it holds.
        """
        self.store.swap(repo_id, branch, graph, epoch=self.get_repo(repo_id).graph_epoch)

    def freshness(self, repo_id: str, *, count_pending: bool = True):
        from gitlas import freshness as _freshness

        return _freshness.for_repo(self.get_repo(repo_id), count_pending=count_pending)

    # ------------------------------------------------------------------- mutations

    def mark_indexed(
        self,
        repo_id: str,
        *,
        sha: str,
        branch: str | None,
        node_count: int = 0,
        edge_count: int = 0,
    ) -> None:
        with _db.transaction(self.conn):
            self.conn.execute(
                """
                UPDATE repos SET indexed_sha = ?, indexed_branch = ?, indexed_at = ?,
                                 node_count = ?, edge_count = ?, state = 'ready',
                                 last_error = NULL, graph_epoch = graph_epoch + 1
                WHERE repo_id = ?
                """,
                (sha, branch, _now(), node_count, edge_count, repo_id),
            )

    def mark_error(self, repo_id: str, message: str) -> None:
        with _db.transaction(self.conn):
            self.conn.execute(
                "UPDATE repos SET state = 'error', last_error = ? WHERE repo_id = ?",
                (message[:2000], repo_id),
            )

    def record_commits(self, repo_id: str, commits: list[plumbing.Commit]) -> int:
        if not commits:
            return 0
        with _db.transaction(self.conn):
            self.conn.executemany(
                """
                INSERT INTO commits (repo_id, sha, author, authored_at, subject)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo_id, sha) DO NOTHING
                """,
                [(repo_id, c.sha, c.author, c.authored_at, c.subject) for c in commits],
            )
        return len(commits)

    def record_blobs(self, repo_id: str, blobs: dict[str, str], sha: str) -> None:
        """Replace the file table for a repo with the tree at `sha`."""
        with _db.transaction(self.conn):
            self.conn.execute("DELETE FROM files WHERE repo_id = ?", (repo_id,))
            self.conn.executemany(
                "INSERT INTO files (repo_id, path, blob_oid, last_change_sha) VALUES (?,?,?,?)",
                [(repo_id, path, oid, sha) for path, oid in blobs.items()],
            )

    def store_node_docs(self, repo_id: str, docs: dict[str, str]) -> int:
        """Replace a repo's doc text. Rewritten wholesale: node ids change on rename."""
        with _db.transaction(self.conn):
            self.conn.execute("DELETE FROM node_docs WHERE repo_id = ?", (repo_id,))
            self.conn.executemany(
                "INSERT INTO node_docs (repo_id, graphify_id, doc) VALUES (?,?,?)",
                [(repo_id, node_id, text) for node_id, text in docs.items()],
            )
        return len(docs)

    def node_docs(self, repo_id: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT graphify_id, doc FROM node_docs WHERE repo_id = ?", (repo_id,)
        ).fetchall()
        return {r["graphify_id"]: r["doc"] for r in rows}

    def store_trace(self, repo_id: str, result) -> None:
        """Replace a repo's artifacts and trace edges.

        Rewritten wholesale rather than merged: edges are derived from the current tree
        and its history, so a stale edge from a deleted requirement has no right to
        survive a re-sync.
        """
        with _db.transaction(self.conn):
            uids = [
                r["stable_uid"]
                for r in self.conn.execute(
                    "SELECT stable_uid FROM node_identity WHERE repo_id = ?", (repo_id,)
                ).fetchall()
            ]
            _delete_trace_edges_for(self.conn, uids)
            self.conn.execute("DELETE FROM trace_edges WHERE repo_id = ?", (repo_id,))
            self.conn.execute(
                "DELETE FROM trace_edges WHERE src_uid LIKE ? OR dst_uid LIKE ?",
                (f"art:{repo_id}:%", f"art:{repo_id}:%"),
            )
            self.conn.execute("DELETE FROM artifacts WHERE repo_id = ?", (repo_id,))

            self.conn.executemany(
                "INSERT INTO artifacts (repo_id, artifact_id, kind, title, source_file, "
                "source_location) VALUES (?,?,?,?,?,?)",
                [
                    (repo_id, a.artifact_id, a.kind, a.title, a.source_file, a.source_location)
                    for a in result.artifacts
                ],
            )
            self.conn.executemany(
                "INSERT OR REPLACE INTO trace_edges (src_uid, dst_uid, relation, tier, "
                "confidence, evidence, first_seen_sha, repo_id) VALUES (?,?,?,?,?,?,?,?)",
                [
                    (e.src_uid, e.dst_uid, e.relation, e.tier, e.confidence,
                     e.evidence, e.first_seen_sha, repo_id)
                    for e in result.edges
                ],
            )

    def artifacts(self, repo_id: str, kind: str | None = None) -> list[dict]:
        query = "SELECT * FROM artifacts WHERE repo_id = ?"
        params: list[str] = [repo_id]
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        rows = self.conn.execute(query + " ORDER BY artifact_id", params).fetchall()
        return [dict(r) for r in rows]

    def uid_lookup(self, repo_id: str):
        """A graphify-id -> stable_uid resolver, loaded once for a whole trace build."""
        rows = self.conn.execute(
            "SELECT graphify_id, stable_uid FROM node_identity "
            "WHERE repo_id = ? AND removed_at_sha IS NULL",
            (repo_id,),
        ).fetchall()
        table = {r["graphify_id"]: r["stable_uid"] for r in rows}
        return table.get

    def log(self, kind: str, repo_id: str | None = None, payload: dict | None = None) -> None:
        with _db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO events (ts, kind, repo_id, payload) VALUES (?,?,?,?)",
                (_now(), kind, repo_id, json.dumps(payload or {})),
            )
