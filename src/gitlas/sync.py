"""Planning and applying a sync: git state in, graph out.

The plan is separated from its application on purpose. Planning is cheap and side-effect
free -- the background refresher runs it on every repo on every tick and must be able to
decide "nothing to do" in milliseconds. Application is slow and only ever happens off the
read path.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from gitlas import doctext, identity
from gitlas.artifacts import trace
from gitlas.compat import adapter
from gitlas.git import changeset, plumbing
from gitlas.git.changeset import Change, ChangeSet, SyncKind
from gitlas.identity import ReconcileStats
from gitlas.settings import SyncConfig
from gitlas.vault import RepoRecord, Vault

__all__ = ["SyncPlan", "SyncResult", "apply_sync", "plan_sync"]

#: Past this share of the tree, a clean full rebuild beats an incremental merge -- and a
#: very large change set also stresses graphify's shrink guard for no benefit.
#: Values live in ``gitlas.settings.SyncConfig``.
_ESCALATE_RATIO = SyncConfig().escalate_ratio
_ESCALATE_FLOOR = SyncConfig().escalate_floor


@dataclass(frozen=True)
class SyncPlan:
    repo_id: str
    kind: SyncKind
    head: str | None
    base: str | None = None
    branch: str | None = None
    changes: list[Change] = field(default_factory=list)
    reason: str = ""

    @property
    def is_noop(self) -> bool:
        return self.kind == "noop"

    @property
    def full_rebuild(self) -> bool:
        """A full rebuild passes ``changed=None``, which is not the same as an empty list.

        An empty list would tell graphify "these zero files changed"; None tells it to
        walk the tree. Conflating them is how an initial index silently produces nothing.
        """
        return self.kind == "initial"

    def to_changeset(self) -> ChangeSet:
        return ChangeSet(
            head=self.head or "",
            kind=self.kind,
            base=self.base,
            branch=self.branch,
            changes=list(self.changes),
        )


@dataclass(frozen=True)
class SyncResult:
    repo_id: str
    kind: SyncKind
    head: str | None
    files_rebuilt: int
    files_pruned: int
    commits_recorded: int
    graph_changed: bool
    identity: ReconcileStats | None = None
    trace: object | None = None
    seeded_from: str | None = None
    renames_carried: int = 0


def plan_sync(repo: RepoRecord, config: SyncConfig | None = None) -> SyncPlan:
    """Decide what, if anything, needs re-extracting. Cheap and side-effect free."""
    root = repo.root
    if not root.is_dir():
        return SyncPlan(repo.repo_id, "noop", None, reason=f"working tree missing: {root}")

    head = plumbing.head_sha(root)
    branch = plumbing.branch(root)
    if head is None:
        return SyncPlan(repo.repo_id, "noop", None, branch=branch, reason="unborn HEAD")

    if repo.indexed_sha is None:
        return SyncPlan(repo.repo_id, "initial", head, branch=branch, reason="never indexed")

    if repo.indexed_sha == head:
        if plumbing.is_dirty(root):
            changes = changeset.worktree(root)
            if changes:
                return SyncPlan(
                    repo.repo_id,
                    "dirty",
                    head,
                    base=repo.indexed_sha,
                    branch=branch,
                    changes=changes,
                    reason=f"{len(changes)} uncommitted change(s)",
                )
        return SyncPlan(repo.repo_id, "noop", head, branch=branch, reason="up to date")

    # The indexed commit can vanish under a force-push, a rebase, or a gc. Falling back
    # to a full index is correct and must never surface as an error.
    if not plumbing.object_exists(root, repo.indexed_sha):
        return SyncPlan(
            repo.repo_id,
            "initial",
            head,
            branch=branch,
            reason=f"indexed commit {repo.indexed_sha[:8]} no longer exists (rewritten history)",
        )

    kind: SyncKind = (
        "fastforward" if plumbing.is_ancestor(root, repo.indexed_sha, head) else "divergent"
    )
    changes = changeset.between(root, repo.indexed_sha, head)

    cfg = config or SyncConfig()
    limit = max(int(cfg.escalate_ratio * plumbing.tree_size(root, head)), cfg.escalate_floor)
    if len(changes) > limit:
        return SyncPlan(
            repo.repo_id,
            "initial",
            head,
            branch=branch,
            reason=f"{len(changes)} changes exceed the incremental threshold ({limit})",
        )

    return SyncPlan(
        repo.repo_id,
        kind,
        head,
        base=repo.indexed_sha,
        branch=branch,
        changes=changes,
        reason=f"{len(changes)} change(s) since {repo.indexed_sha[:8]}",
    )


def apply_sync(vault: Vault, repo: RepoRecord, plan: SyncPlan) -> SyncResult:
    """Execute a plan. Slow; never called from the read path."""
    if plan.is_noop or plan.head is None:
        return SyncResult(repo.repo_id, "noop", repo.indexed_sha, 0, 0, 0, False)

    cfg = vault.config
    cs = plan.to_changeset()
    out_dir = vault.graph_dir(repo, plan.branch)
    pruned = cs.prune_sources()

    # Seed a not-yet-indexed branch from the nearest one we already have, so switching
    # branches costs a delta instead of the full rebuild graphify's own post-checkout
    # hook performs.
    seeded_from = _seed_branch(vault, repo, plan, out_dir)

    rebuild_paths = None if plan.full_rebuild else cs.rebuild_paths(repo.root)
    if rebuild_paths is not None and not (out_dir / "graph.json").exists():
        # Nothing to build on: an incremental plan against a missing graph would merge
        # a handful of files into the void and call it an index.
        rebuild_paths = None

    # A rebuild with nothing to rebuild and nothing to prune is a no-op that still costs
    # a process spawn.
    if rebuild_paths is not None and not rebuild_paths and not pruned:
        return SyncResult(repo.repo_id, plan.kind, plan.head, 0, 0, 0, False)

    # Identity first: rewrite paths for renamed files BEFORE extraction, so the rebuilt
    # nodes rebind to rows that already carry their history. Reversing this order makes
    # every moved symbol look new.
    renames_carried = identity.apply_renames(vault.conn, repo.repo_id, cs.renames())

    try:
        graph_changed = adapter.rebuild(
            repo.root,
            out_dir,
            rebuild_paths,
            # Deletions legitimately shrink the graph. graphify's shrink guard exists to
            # catch *unexplained* loss; here we can explain it, so we bypass it.
            force=bool(pruned),
        )
    except adapter.RebuildError as exc:
        vault.mark_error(repo.repo_id, str(exc))
        raise

    commits = plumbing.log_range(repo.root, plan.base, plan.head)
    recorded = vault.record_commits(repo.repo_id, commits)
    vault.record_blobs(repo.repo_id, plumbing.ls_tree_blobs(repo.root, plan.head), plan.head)

    stats = None
    trace_result = None
    graph = None
    graph_json = out_dir / "graph.json"
    if graph_json.exists():
        from gitlas.retrieve.pack import load_graph

        try:
            graph = load_graph(graph_json)
        except (OSError, ValueError):
            graph = None
    if graph is not None:
        stats = identity.reconcile(vault.conn, repo.repo_id, graph, plan.head)
        # Index the prose alongside the structure. Cheap here, once per sync;
        # impossible to do well per query.
        docs = doctext.extract_docs(repo.root, graph)
        vault.store_node_docs(repo.repo_id, docs)

        # The SDLC layer: requirements, ADRs and the edges tying them to code and tests.
        # Built after identity so every edge is anchored to a stable_uid and therefore
        # survives a rename for free.
        trace_result = trace.build(
            root=repo.root,
            repo_id=repo.repo_id,
            graph=graph,
            docs=docs,
            tracked_files=plumbing.ls_tree_blobs(repo.root, plan.head),
            shas=[c.sha for c in commits[: cfg.trace.commits_scanned]],
            uid_of=vault.uid_lookup(repo.repo_id),
            prefixes=cfg.trace.prefixes,
            max_commit_fanout=cfg.trace.max_commit_fanout,
        )
        vault.store_trace(repo.repo_id, trace_result)

    nodes, edges = _graph_counts(out_dir)
    vault.mark_indexed(
        repo.repo_id,
        sha=plan.head,
        branch=plan.branch,
        node_count=nodes,
        edge_count=edges,
    )
    # Publish to any resident store so the next query sees this build without doing I/O.
    if graph is not None and plan.branch:
        vault.publish_graph(repo.repo_id, plan.branch, graph)
    if cfg.sync.branch_retention:
        vault.prune_branch_graphs(
            repo.repo_id, keep=cfg.sync.branch_retention, protect=plan.branch
        )

    vault.log(
        "repo.synced",
        repo.repo_id,
        {
            "kind": plan.kind,
            "head": plan.head,
            "rebuilt": len(rebuild_paths) if rebuild_paths is not None else None,
            "pruned": len(pruned),
            "nodes": nodes,
            "seeded_from": seeded_from,
            "identity": str(stats) if stats else None,
            "trace": trace_result.summary() if trace_result else None,
        },
    )

    return SyncResult(
        repo_id=repo.repo_id,
        kind=plan.kind,
        head=plan.head,
        files_rebuilt=len(rebuild_paths) if rebuild_paths is not None else -1,
        files_pruned=len(pruned),
        commits_recorded=recorded,
        graph_changed=graph_changed,
        identity=stats,
        trace=trace_result,
        seeded_from=seeded_from,
        renames_carried=renames_carried,
    )


def _seed_branch(vault: Vault, repo: RepoRecord, plan: SyncPlan, out_dir: Path) -> str | None:
    """Copy the previously indexed branch's graph dir when this branch has none.

    The AST cache underneath is content-addressed, so it is branch-independent -- copying
    it means a feature branch touching twelve files re-extracts twelve files rather than
    the whole tree. That is the entire reason per-branch output directories are worth
    having.

    Returns the branch it copied from, or None when there was nothing to copy.
    """
    if plan.branch is None or (out_dir / "graph.json").exists():
        return None
    source_branch = repo.indexed_branch
    if not source_branch or source_branch == plan.branch:
        return None

    source_dir = vault.graph_dir(repo, source_branch)
    if not (source_dir / "graph.json").exists() or source_dir.resolve() == out_dir.resolve():
        return None

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    shutil.copytree(source_dir, out_dir)
    return source_branch


def _graph_counts(out_dir: Path) -> tuple[int, int]:
    graph_json = Path(out_dir) / "graph.json"
    if not graph_json.exists():
        return 0, 0
    try:
        data = json.loads(graph_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, 0
    return len(data.get("nodes", [])), len(data.get("links", data.get("edges", [])))


def sync_repo(vault: Vault, repo_id: str) -> SyncResult:
    """Plan and apply in one step. The CLI entry point."""
    repo = vault.refresh_head(repo_id)
    return apply_sync(vault, repo, plan_sync(repo, vault.config.sync))
