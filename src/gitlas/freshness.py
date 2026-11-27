"""How far behind the graph is, reported on every answer.

Invariant 3 in CONTEXT.md. The incumbents in this space make you re-index by hand and
then answer as if the index were current; the literature is explicit that a code graph
is a snapshot of one commit and must say which. An agent that knows a pack was built
three commits ago can decide to re-read a file. An agent told nothing cannot.

Computing this must never fail a query, so every git call here degrades to a safe value
rather than raising.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from gitlas.git import plumbing
from gitlas.vault import RepoRecord

__all__ = ["Freshness", "for_repo"]


@dataclass(frozen=True)
class Freshness:
    indexed_sha: str | None
    head_sha: str | None
    indexed_at: str | None
    commits_behind: int
    files_pending: int
    stale: bool
    dirty: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> str:
        """One line an agent (or a human) can read without parsing anything."""
        if self.indexed_sha is None:
            return "not indexed"
        if not self.stale and not self.dirty:
            return f"fresh at {self.indexed_sha[:8]}"
        parts = []
        if self.commits_behind:
            parts.append(f"{self.commits_behind} commit(s) behind")
        if self.files_pending:
            parts.append(f"{self.files_pending} uncommitted file(s)")
        detail = ", ".join(parts) or "behind HEAD"
        return f"STALE at {self.indexed_sha[:8]} ({detail})"


def for_repo(repo: RepoRecord, *, count_pending: bool = True) -> Freshness:
    """Measure how far `repo`'s graph trails its working tree.

    `count_pending` is skippable because `git status` is the most expensive call here and
    the refresher runs this across every repo on every tick.
    """
    root = repo.root
    if not root.is_dir():
        return Freshness(
            indexed_sha=repo.indexed_sha,
            head_sha=repo.head_sha,
            indexed_at=repo.indexed_at,
            commits_behind=0,
            files_pending=0,
            stale=True,
            dirty=False,
        )

    head = plumbing.head_sha(root) or repo.head_sha
    indexed = repo.indexed_sha

    behind = 0
    if indexed and head and indexed != head and plumbing.object_exists(root, indexed):
        behind = plumbing.commit_count(root, indexed, head)

    pending = 0
    dirty = False
    if count_pending:
        from gitlas.git import changeset

        worktree_changes = changeset.worktree(root)
        pending = len(worktree_changes)
        dirty = pending > 0

    return Freshness(
        indexed_sha=indexed,
        head_sha=head,
        indexed_at=repo.indexed_at,
        commits_behind=behind,
        files_pending=pending,
        # Uncommitted edits mean the graph does not describe what is on disk, even when
        # the indexed commit matches HEAD.
        stale=bool(indexed is None or (head and indexed != head) or dirty),
        dirty=dirty,
    )
