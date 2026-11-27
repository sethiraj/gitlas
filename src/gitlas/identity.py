"""Stable node identity across renames.

graphify derives node ids from label plus source path, so ``git mv`` necessarily changes
every id in the moved file. Patching that upstream would mean owning extraction; instead
Gitlas keeps its own ``stable_uid`` beside the derived id and rebinds it after each
rebuild.

The order matters and is easy to get wrong:

1. **Before** the rebuild, rewrite ``source_file`` on rows whose file git says was
   renamed. The natural key ``(repo_id, source_file, label, kind)`` then already points
   at the new path.
2. **After** the rebuild, reconcile against the new graph: rows that match keep their
   ``stable_uid`` and pick up the new ``graphify_id``; genuinely new nodes get a uid and
   a ``first_seen_sha``; nodes that vanished are soft-deleted.

Do the rename pass afterwards instead and every moved symbol looks new, which silently
resets its history -- the exact thing this table exists to prevent.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from gitlas import db as _db

if TYPE_CHECKING:  # pragma: no cover
    import sqlite3

    import networkx as nx

__all__ = ["ReconcileStats", "apply_renames", "reconcile", "uid_for"]


@dataclass(frozen=True)
class ReconcileStats:
    added: int = 0
    carried: int = 0
    removed: int = 0
    revived: int = 0

    def __str__(self) -> str:
        return (
            f"+{self.added} new, {self.carried} carried, "
            f"-{self.removed} removed, {self.revived} revived"
        )


def _kind_of(attrs: dict) -> str:
    """A coarse node kind. graphify has no explicit field, so infer from the label.

    Labels for callables end in ``()``; nodes whose label matches their file's basename
    are the file node itself. Everything else is a symbol.
    """
    label = str(attrs.get("label", ""))
    if label.endswith("()"):
        return "callable"
    source = str(attrs.get("source_file") or "")
    if source and label and source.replace("\\", "/").endswith(label):
        return "file"
    return "symbol"


def apply_renames(
    conn: sqlite3.Connection, repo_id: str, renames: list[tuple[str, str]]
) -> int:
    """Point identity rows at their new paths. Call before the rebuild.

    A rename onto a path that already has rows (git reports a rename where we also had
    an unrelated file) would violate the unique key, so the pre-existing rows are
    retired first -- the incoming file is the one that now owns that path.
    """
    if not renames:
        return 0
    moved = 0
    with _db.transaction(conn):
        for old_path, new_path in renames:
            conn.execute(
                "DELETE FROM node_identity WHERE repo_id = ? AND source_file = ?",
                (repo_id, new_path),
            )
            cursor = conn.execute(
                """
                UPDATE node_identity SET source_file = ?
                WHERE repo_id = ? AND source_file = ? AND removed_at_sha IS NULL
                """,
                (new_path, repo_id, old_path),
            )
            moved += cursor.rowcount or 0
    return moved


def uid_for(conn: sqlite3.Connection, repo_id: str, graphify_id: str) -> str | None:
    """The durable handle for a derived node id, if we have one."""
    row = conn.execute(
        """
        SELECT stable_uid FROM node_identity
        WHERE repo_id = ? AND graphify_id = ? AND removed_at_sha IS NULL
        """,
        (repo_id, graphify_id),
    ).fetchone()
    return row["stable_uid"] if row else None


def reconcile(
    conn: sqlite3.Connection, repo_id: str, graph: nx.DiGraph, sha: str
) -> ReconcileStats:
    """Bring ``node_identity`` in line with a freshly built graph. Call after the rebuild."""
    observed: dict[tuple[str, str, str], str] = {}
    for node_id, attrs in graph.nodes(data=True):
        source = attrs.get("source_file")
        if not source:
            # Nodes without a file (external libraries) have no stable location, so
            # there is nothing durable to anchor an identity to.
            continue
        key = (str(source), str(attrs.get("label", node_id)), _kind_of(attrs))
        observed[key] = str(node_id)

    rows = conn.execute(
        "SELECT stable_uid, source_file, label, kind, graphify_id, removed_at_sha "
        "FROM node_identity WHERE repo_id = ?",
        (repo_id,),
    ).fetchall()
    existing = {(r["source_file"], r["label"], r["kind"]): r for r in rows}

    added = carried = removed = revived = 0
    with _db.transaction(conn):
        for key, graphify_id in observed.items():
            row = existing.get(key)
            if row is None:
                conn.execute(
                    """
                    INSERT INTO node_identity (stable_uid, repo_id, source_file, label,
                                               kind, graphify_id, first_seen_sha,
                                               last_modified_sha)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex, repo_id, key[0], key[1], key[2], graphify_id, sha, sha),
                )
                added += 1
                continue

            was_removed = row["removed_at_sha"] is not None
            conn.execute(
                """
                UPDATE node_identity
                SET graphify_id = ?, last_modified_sha = ?, removed_at_sha = NULL
                WHERE stable_uid = ?
                """,
                (graphify_id, sha, row["stable_uid"]),
            )
            if was_removed:
                # A symbol deleted and later restored keeps its original uid and
                # first_seen_sha; the history is one story, not two.
                revived += 1
            else:
                carried += 1

        for key, row in existing.items():
            if key in observed or row["removed_at_sha"] is not None:
                continue
            # Soft delete: "when did this disappear" stays answerable.
            conn.execute(
                "UPDATE node_identity SET removed_at_sha = ? WHERE stable_uid = ?",
                (sha, row["stable_uid"]),
            )
            removed += 1

    return ReconcileStats(added=added, carried=carried, removed=removed, revived=revived)


def live_count(conn: sqlite3.Connection, repo_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM node_identity WHERE repo_id = ? AND removed_at_sha IS NULL",
        (repo_id,),
    ).fetchone()
    return int(row["n"])
