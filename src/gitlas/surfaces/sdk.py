"""Gitlas as a Python library -- the reference implementation of every surface.

The MCP server and the framework adapters are thin wrappers over this class. Keeping the
logic here, transport-free, means it is testable without spawning a process, and a
LangGraph or CrewAI agent written in Python can call it directly instead of paying for a
process boundary and a JSON-RPC round trip it does not need.

Two properties are enforced here rather than left to each caller:

* **A query never blocks on a reindex** (CONTEXT.md invariant 1). Graphs come from a
  resident store; the only blocking path is ``sync(wait=True)``.
* **Every answer carries freshness** (invariant 3), so an agent always knows which commit
  it is looking at.

Thread safety: MCP servers may run tool calls on worker threads, and a sqlite connection
belongs to the thread that opened it. Each thread therefore gets its own ``Vault``, while
all of them share one graph store -- so a rebuild published from any thread is visible
to every reader.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gitlas import compose as _compose
from gitlas import sync as _sync
from gitlas import tracequery
from gitlas.artifacts.classify import is_test_path
from gitlas.compat import adapter
from gitlas.config import Settings
from gitlas.crossrepo import link as _link
from gitlas.git import changeset
from gitlas.graphstore import JsonGraphStore
from gitlas.retrieve import pack as _pack
from gitlas.scope import Scope
from gitlas.settings import GitlasConfig
from gitlas.tokens import count_text, counter
from gitlas.vault import RepoRecord, Vault, VaultError

__all__ = ["Gitlas", "GitlasError", "ImpactReport", "RepoStatus", "SourceReport"]

_ID_SHAPE = re.compile(r"^[A-Za-z]{2,10}[-_ ]?\d{1,6}$")
_RANGE_SHAPE = re.compile(r"^[\w./~^@{}-]+\.\.\.?[\w./~^@{}-]+$")
_LINE = re.compile(r"L?(\d+)")
_PATH_REF = re.compile(r"^(?P<path>.+?)(?:[:#]L?(?P<line>\d+))?$")
_UID = re.compile(r"^[0-9a-f]{32}$")
_PY_DECL = re.compile(r"^(\s*)(?:async\s+def|def|class)\b")
_WORKTREE_TARGETS = frozenset({"working-tree", "worktree", "uncommitted", "dirty"})

#: Bounds on caller-supplied sizes live in ``GitlasConfig.limits``: an agent asking for a
#: 10 MB pack is almost always a mistake, and the limits keep one bad call from flooding
#: its own context window.
_SQL_CHUNK = 500
#: Pack handles are remembered per session; this caps how many sessions are remembered.
_MAX_SESSIONS = 1024
#: Composites are cached per scope; a handful of Spaces covers an organisation.
_COMPOSITE_SLOTS = 8
_DEFAULT_SESSION = "default"


class GitlasError(RuntimeError):
    """A problem the caller can act on. The message says what to do next."""


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _has_space(text: str) -> bool:
    return any(ch.isspace() for ch in text)


# ---------------------------------------------------------------------------- results


@dataclass
class RepoStatus:
    repo_id: str
    name: str
    root: str
    branch: str | None
    nodes: int
    state: str
    freshness: dict[str, Any]
    summary: str
    last_error: str | None = None
    depends_on: list[str] = field(default_factory=list)

    def render(self) -> str:
        line = f"{self.repo_id}  [{self.branch or 'detached'}]  {self.nodes} nodes  {self.summary}"
        if self.depends_on:
            line += f"\n    depends on: {', '.join(self.depends_on)}"
        if self.last_error:
            line += f"\n    error: {self.last_error[:200]}"
        return line


@dataclass(frozen=True)
class ImpactHit:
    label: str
    source_file: str | None
    source_location: str | None
    depth: int
    via: str

    def where(self) -> str:
        if not self.source_file:
            return ""
        return f" [{self.source_file}{':' + self.source_location if self.source_location else ''}]"


@dataclass
class ImpactReport:
    target: str
    seeded_from: str
    changed: list[ImpactHit] = field(default_factory=list)
    affected: list[ImpactHit] = field(default_factory=list)
    requirements: list[tuple[str, str]] = field(default_factory=list)
    tests: list[tuple[str, str]] = field(default_factory=list)
    freshness: dict[str, Any] = field(default_factory=dict)
    token_count: int = 0
    truncated: bool = False
    degraded: str | None = None
    text: str = ""

    def render(self) -> str:
        return self.text


@dataclass(frozen=True)
class SourceSnippet:
    ref: str
    path: str | None
    start: int = 0
    end: int = 0
    text: str = ""
    error: str | None = None


@dataclass
class SourceReport:
    snippets: list[SourceSnippet]
    token_count: int = 0

    def render(self) -> str:
        blocks = []
        for snip in self.snippets:
            if snip.error:
                blocks.append(f"--- {snip.ref}: {snip.error}")
            else:
                blocks.append(f"--- {snip.path}:L{snip.start}-L{snip.end}\n{snip.text}")
        return "\n\n".join(blocks) if blocks else "(no refs given)"


@dataclass
class _Sections:
    """Several per-repository reports rendered as one answer."""

    parts: list[tuple[str, Any]]

    def render(self) -> str:
        return "\n\n".join(f"## {repo_id}\n{report.render()}" for repo_id, report in self.parts)


# ------------------------------------------------------------------------------- core


class Gitlas:
    """Open a vault and answer questions about the repositories in it.

    >>> g = Gitlas()                                   # ~/.gitlas, or $GITLAS_HOME
    >>> print(g.pack("how are tokens validated").render())
    >>> print(g.trace("REQ-1").render())
    """

    def __init__(
        self,
        home: Path | str | None = None,
        *,
        store: JsonGraphStore | None = None,
        config: GitlasConfig | None = None,
    ):
        self.settings = Settings.resolve(home)
        self.config = config or GitlasConfig()
        self.store = store or JsonGraphStore(self._graph_path, capacity=self.config.graph_capacity)
        self._local = threading.local()
        self._lock = threading.RLock()
        self._vaults: list[Vault] = []
        # Pack handles ("n3") per session. One shared table let one caller's handle
        # resolve against another caller's pack -- harmless for one user, a data leak for
        # many. Bounded, oldest session first out.
        self._handles: OrderedDict[str, dict[str, tuple[str, str]]] = OrderedDict()
        self._doc_cache: dict[str, tuple[int, dict[str, str]]] = {}
        self._composite = _compose.CompositeCache(_COMPOSITE_SLOTS)

    @classmethod
    def open(cls, home: Path | str | None = None) -> Gitlas:
        return cls(home)

    def __enter__(self) -> Gitlas:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            for vault in self._vaults:
                # A connection opened by another thread cannot be closed from this one;
                # the process is going away regardless, so there is nothing to do.
                with contextlib.suppress(Exception):
                    vault.close()
            self._vaults.clear()

    # ------------------------------------------------------------------ plumbing

    def _graph_path(self, repo_id: str, branch: str) -> Path:
        return self.settings.graph_dir(repo_id, branch) / "graph.json"

    @property
    def vault(self) -> Vault:
        """This thread's vault. Every thread shares ``self.store``."""
        vault = getattr(self._local, "vault", None)
        if vault is None:
            vault = Vault(self.settings, config=self.config)
            vault._store = self.store
            self._local.vault = vault
            with self._lock:
                self._vaults.append(vault)
        return vault

    def _records(self, scope: Scope | None) -> list[RepoRecord]:
        """Registered repos visible in `scope`; everything else behaves as if absent."""
        records = self.vault.list_repos()
        if scope is None:
            return records
        return [r for r in records if scope.permits(r.repo_id)]

    def sync_targets(self, repo: str | None = None, *, scope: Scope | None = None) -> list[str]:
        """The repository ids ``sync(repo)`` would re-index, resolved exactly as it does.

        For callers that queue the work elsewhere (the server's worker) but must accept
        the same names and refuse the same repositories.
        """
        return [r.repo_id for r in self._targets(repo, scope)]

    def _targets(self, repo: str | None, scope: Scope | None) -> list[RepoRecord]:
        targets = [self._repo(repo, scope)] if repo else self._records(scope)
        if not targets:
            raise GitlasError("no repositories registered - run `gitlas add <path>` first")
        return targets

    def _repo(self, repo: str | None, scope: Scope | None = None) -> RepoRecord:
        repos = self._records(scope)
        if not repos:
            if scope is not None and scope.restricted:
                raise GitlasError("no repositories are available in your scope")
            raise GitlasError("no repositories registered - run `gitlas add <path>` first")
        if repo:
            wanted = repo.strip().lower()
            for matcher in (
                lambda r: r.repo_id.lower() == wanted,
                lambda r: r.name.lower() == wanted,
                lambda r: r.repo_id.lower().startswith(wanted),
            ):
                matches = [r for r in repos if matcher(r)]
                if len(matches) == 1:
                    return matches[0]
            known = ", ".join(r.repo_id for r in repos)
            raise GitlasError(f"no single repository matches '{repo}'. Known: {known}")
        if len(repos) == 1:
            return repos[0]
        known = ", ".join(r.repo_id for r in repos)
        raise GitlasError(f"{len(repos)} repositories are registered; pass repo= one of: {known}")

    def _branch(self, record: RepoRecord) -> str:
        return record.indexed_branch or record.tracked_branch or "detached"

    def _graph(self, record: RepoRecord):
        graph = self.store.get(record.repo_id, self._branch(record))
        if graph is None:
            raise GitlasError(
                f"no graph for {record.repo_id} yet - it has never been indexed or is still "
                "indexing. Request one with gitlas_repos(action='sync')."
            )
        return graph

    def _docs(self, record: RepoRecord) -> dict[str, str]:
        """Doc text, cached per build: reloaded only when the graph epoch moves."""
        with self._lock:
            cached = self._doc_cache.get(record.repo_id)
        if cached and cached[0] == record.graph_epoch:
            return cached[1]
        docs = self.vault.node_docs(record.repo_id)
        with self._lock:
            self._doc_cache[record.repo_id] = (record.graph_epoch, docs)
        return docs

    def _handles_for(self, session: str) -> dict[str, tuple[str, str]]:
        with self._lock:
            return self._handles.get(session, {})

    def _remember_handles(self, session: str, handles: dict[str, tuple[str, str]]) -> None:
        with self._lock:
            self._handles[session] = handles
            self._handles.move_to_end(session)
            while len(self._handles) > _MAX_SESSIONS:
                self._handles.popitem(last=False)

    @property
    def _count_pending(self) -> bool:
        # On a server the worktree is a managed clone nobody edits; asking git for
        # uncommitted changes there costs a process spawn and carries no information.
        return not self.config.server_mode

    def _freshness(self, record: RepoRecord) -> dict[str, Any]:
        return self.vault.freshness(record.repo_id, count_pending=self._count_pending).as_dict()

    def _check_worktree(self, scope: Scope | None) -> None:
        if self.config.server_mode or (scope is not None and not scope.allow_worktree):
            raise GitlasError(
                "uncommitted-change impact is not available here: the server indexes pushed "
                "commits, not your working tree. Pass a symbol, a file or a commit range."
            )

    def _multi(self, repo: str | None, scope: Scope | None = None) -> bool:
        """A call without ``repo`` spans every visible repository once there is more than one."""
        return repo is None and len(self._records(scope)) > 1

    def _composite_view(self, scope: Scope | None = None):
        """(graph, docs, freshness) across the visible indexed repos; rebuilt only when stale.

        The composite is built from the repos in `scope` only, and ``compose.build`` adds a
        cross-repo edge only when both ends are members, so an edge can never reveal a
        repository outside the scope.
        """
        records = [r for r in self._records(scope) if r.indexed_sha]
        if not records:
            raise GitlasError("no repository has been indexed yet - run `gitlas sync`")
        conn = self.vault.conn
        key = _compose.cache_key(conn, [(r.repo_id, r.graph_epoch) for r in records])
        cached = self._composite.get(key)
        if cached is None:
            parts, docs = [], {}
            for record in records:
                graph = self.store.get(record.repo_id, self._branch(record))
                if graph is not None:
                    parts.append((record.repo_id, graph))
                    docs[record.repo_id] = self._docs(record)
            cached = _compose.build(conn, parts, docs)
            self._composite.put(key, cached)
        graph, docs = cached
        per_repo = {
            r.repo_id: self.vault.freshness(r.repo_id, count_pending=self._count_pending)
            for r in records
        }
        freshness = {
            "indexed_sha": f"{len(records)} repos",
            "stale": any(f.stale for f in per_repo.values()),
            "commits_behind": sum(f.commits_behind for f in per_repo.values()),
            "repos": {repo_id: f.summary() for repo_id, f in per_repo.items()},
        }
        return graph, docs, freshness

    def link(self) -> _link.LinkResult:
        """Recompute cross-repository links for the whole vault."""
        return _link.link_all(self.vault)

    def dependencies(self, scope: Scope | None = None) -> list[tuple[str, str, str]]:
        """(from repo, to repo, evidence) for every cross-repo dependency in `scope`."""
        rows = _link.dependencies(self.vault.conn)
        if scope is None:
            return rows
        return [row for row in rows if scope.permits(row[0]) and scope.permits(row[1])]

    # ----------------------------------------------------------------------- repos

    def repos(self, scope: Scope | None = None) -> list[RepoStatus]:
        out = []
        depends: dict[str, list[str]] = {}
        for src, dst, _ in self.dependencies(scope):
            depends.setdefault(src, []).append(dst)
        for record in self._records(scope):
            fresh = self.vault.freshness(record.repo_id, count_pending=self._count_pending)
            out.append(
                RepoStatus(
                    repo_id=record.repo_id,
                    name=record.name,
                    root=str(record.root),
                    branch=record.tracked_branch,
                    nodes=record.node_count,
                    state=record.state,
                    freshness=fresh.as_dict(),
                    summary=fresh.summary(),
                    last_error=record.last_error,
                    depends_on=sorted(set(depends.get(record.repo_id, []))),
                )
            )
        return out

    def sync(
        self, repo: str | None = None, *, wait: bool = True, scope: Scope | None = None
    ) -> str:
        """Bring graphs up to date.

        ``wait=True`` (the library default) re-indexes now and blocks. ``wait=False``
        queues the request for the background refresher and returns at once -- the MCP
        tool defaults to that, because an agent's turn must not stall on a rebuild. A
        queued request only completes if a refresher is running (``gitlas serve`` and
        ``gitlas watch`` both run one).
        """
        targets = self._targets(repo, scope)

        if not wait:
            self.settings.queue_path.parent.mkdir(parents=True, exist_ok=True)
            with self.settings.queue_path.open("a", encoding="utf-8") as handle:
                for record in targets:
                    entry = {"repo": record.repo_id, "sha": record.head_sha}
                    handle.write(json.dumps(entry) + "\n")
            names = ", ".join(r.repo_id for r in targets)
            return (
                f"queued a re-index of {names}. Answers keep flowing from the current graph "
                "and report staleness until the new build lands; pass wait=true to block."
            )

        lines = []
        changed = False
        for record in targets:
            try:
                result = _sync.sync_repo(self.vault, record.repo_id)
            except (VaultError, adapter.RebuildError) as exc:
                lines.append(f"{record.repo_id}: failed - {exc}")
                continue
            if result.kind == "noop":
                lines.append(f"{record.repo_id}: already up to date")
                continue
            changed = True
            rebuilt = "all" if result.files_rebuilt < 0 else str(result.files_rebuilt)
            lines.append(f"{record.repo_id}: {result.kind}, re-extracted {rebuilt} file(s)")
        if changed and len(self.vault.list_repos()) > 1:
            # Links depend on every repo, so they are recomputed once after all rebuilds.
            lines.append(f"cross-repo: {self.link().summary()}")
        return "\n".join(lines)

    # ------------------------------------------------------------------------ pack

    def pack(
        self,
        question: str,
        *,
        repo: str | None = None,
        budget_tokens: int = 2000,
        depth: int = 2,
        scope: Scope | None = None,
        session: str = _DEFAULT_SESSION,
    ) -> _pack.ContextPack:
        """A token-bounded context pack for a free-text question."""
        if not question or not question.strip():
            raise GitlasError("question is empty")
        limits = self.config.limits
        owner = None
        if self._multi(repo, scope):
            graph, docs, freshness = self._composite_view(scope)
        else:
            record = self._repo(repo, scope)
            owner = record.repo_id
            graph, docs = self._graph(record), self._docs(record)
            freshness = self._freshness(record)
        result = _pack.build_pack(
            graph,
            question,
            budget_tokens=_clamp(budget_tokens, limits.min_budget, limits.max_budget),
            depth=_clamp(depth, 1, limits.max_depth),
            freshness=freshness,
            docs=docs,
            config=self.config.retrieval,
        )
        # Handles are only meaningful relative to the pack that minted them, so the latest
        # pack's handles replace that session's previous ones. Composite ids are split back
        # into (repo, local id) so gitlas_source can find the real file.
        handles = {}
        for ref in result.refs:
            repo_of, local = _compose.split_id(ref.node_id)
            handles[ref.handle] = (repo_of or owner, local)
        self._remember_handles(session, handles)
        return result

    # ----------------------------------------------------------------------- trace

    def trace(
        self,
        target: str | None = None,
        *,
        repo: str | None = None,
        direction: str = "auto",
        scope: Scope | None = None,
    ):
        """Requirement <-> code <-> test.

        ``target`` may be an artifact id (``REQ-12``) or a symbol; which one is told apart by
        shape so callers never need to know. With no target, returns the coverage report.
        """
        conn = self.vault.conn
        if self._multi(repo, scope):
            records = self._records(scope)
            if not target or not target.strip():
                return _Sections(
                    [(r.repo_id, tracequery.coverage(conn, r.repo_id)) for r in records]
                )
            for r in records:
                view = self.trace(target, repo=r.repo_id, direction=direction, scope=scope)
                if view.resolved is not None:
                    return view
            return tracequery.TraceView(target=target, resolved=None)
        record = self._repo(repo, scope)
        if not target or not target.strip():
            return tracequery.coverage(conn, record.repo_id)

        looks_like_id = bool(_ID_SHAPE.match(target.strip()))
        order = ["forward", "backward"] if looks_like_id else ["backward", "forward"]
        if direction in ("forward", "backward"):
            order = [direction]
        for attempt in order:
            view = (
                tracequery.forward(conn, record.repo_id, target)
                if attempt == "forward"
                else tracequery.backward(conn, record.repo_id, target)
            )
            if view.resolved is not None:
                return view
        return tracequery.TraceView(target=target, resolved=None)

    # ---------------------------------------------------------------------- impact

    def _nodes_in_files(self, graph, paths: list[str]) -> list[str]:
        wanted = {p.replace("\\", "/") for p in paths if p}
        return [
            str(node_id)
            for node_id, attrs in graph.nodes(data=True)
            if str(attrs.get("source_file") or "").replace("\\", "/") in wanted
            and not _has_space(str(attrs.get("label", "")))
        ]

    def _impact_seeds(
        self,
        record: RepoRecord,
        graph,
        target: str,
        scope: Scope | None = None,
        session: str = _DEFAULT_SESSION,
    ) -> tuple[list[str], str]:
        text = target.strip()

        if text.lower() in _WORKTREE_TARGETS:
            self._check_worktree(scope)
            changes = changeset.worktree(record.root)
            paths = [c.path for c in changes] + [c.old_path for c in changes if c.old_path]
            return self._nodes_in_files(graph, paths), f"{len(changes)} uncommitted file(s)"

        if _RANGE_SHAPE.match(text):
            base, _, head = text.replace("...", "..").partition("..")
            try:
                changes = changeset.between(record.root, base, head)
            except Exception as exc:
                raise GitlasError(f"could not diff the range '{text}': {exc}") from exc
            paths = [c.path for c in changes] + [c.old_path for c in changes if c.old_path]
            return self._nodes_in_files(graph, paths), f"{len(changes)} file(s) changed in {text}"

        normalised = text.replace("\\", "/")
        sources = {
            str(a.get("source_file") or "").replace("\\", "/")
            for _, a in graph.nodes(data=True)
        }
        matching = [s for s in sources if s and (s == normalised or s.endswith("/" + normalised))]
        if matching:
            return self._nodes_in_files(graph, matching), f"file {matching[0]}"

        handle = self._handles_for(session).get(text)
        if handle and handle[0] == record.repo_id and handle[1] in graph:
            return [handle[1]], f"pack handle {text}"

        for query in (text, f"{text}()"):
            seed = adapter.resolve_seed(graph, query)
            if seed and seed in graph:
                return [str(seed)], f"symbol {graph.nodes[seed].get('label', seed)}"

        scored = _pack.score_nodes(graph, text, self._docs(record))
        if scored:
            return [scored[0][1]], f"best match for '{text}'"
        return [], "nothing matched"

    def _hit(self, graph, node_id: str, depth: int, via: str) -> ImpactHit:
        attrs = graph.nodes[node_id]
        loc = attrs.get("source_location")
        return ImpactHit(
            label=adapter.sanitize(str(attrs.get("label", node_id))),
            source_file=attrs.get("source_file"),
            source_location=str(loc) if loc else None,
            depth=depth,
            via=via,
        )

    def _trace_context(self, record: RepoRecord, node_ids: list[str], graph):
        """Requirements the touched code implements, and tests that cover it."""
        uid_of = self.vault.uid_lookup(record.repo_id)
        uids = [u for u in (uid_of(n) for n in node_ids) if u]
        conn = self.vault.conn
        requirements: dict[str, str] = {}
        tests: dict[str, str] = {}

        for i in range(0, len(uids), _SQL_CHUNK):
            chunk = uids[i : i + _SQL_CHUNK]
            marks = ",".join("?" * len(chunk))
            for row in conn.execute(
                f"SELECT dst_uid FROM trace_edges WHERE relation = 'implements' "
                f"AND src_uid IN ({marks}) AND dst_uid LIKE 'art:%'",
                chunk,
            ).fetchall():
                artifact_id = row["dst_uid"].rsplit(":", 1)[-1]
                art = conn.execute(
                    "SELECT title FROM artifacts WHERE repo_id = ? AND artifact_id = ?",
                    (record.repo_id, artifact_id),
                ).fetchone()
                requirements[artifact_id] = (art["title"] if art else "") or ""
            for row in conn.execute(
                f"SELECT n.label, n.source_file FROM trace_edges e "
                f"JOIN node_identity n ON n.stable_uid = e.src_uid "
                f"WHERE e.relation = 'covers' AND e.dst_uid IN ({marks})",
                chunk,
            ).fetchall():
                tests[row["label"]] = row["source_file"] or ""

        # A test reached by the dependency walk itself is also a test to run.
        for node_id in node_ids:
            source = str(graph.nodes[node_id].get("source_file") or "")
            label = str(graph.nodes[node_id].get("label", ""))
            if source and is_test_path(source) and label.endswith("()"):
                tests.setdefault(label, source)

        return sorted(requirements.items()), sorted(tests.items())

    def _impact_seeds_multi(
        self,
        graph,
        docs,
        target: str,
        scope: Scope | None = None,
        session: str = _DEFAULT_SESSION,
    ) -> tuple[list[str], str]:
        text = target.strip()
        repos = {r.repo_id: r for r in self._records(scope)}
        if text.lower() in _WORKTREE_TARGETS:
            self._check_worktree(scope)
            seeds: list[str] = []
            total = 0
            for repo_id, record in repos.items():
                changes = changeset.worktree(record.root)
                total += len(changes)
                paths = [f"{repo_id}/{p}" for c in changes for p in (c.path, c.old_path) if p]
                seeds += self._nodes_in_files(graph, paths)
            return seeds, f"{total} uncommitted file(s) across {len(repos)} repos"
        if _RANGE_SHAPE.match(text):
            raise GitlasError("a commit range belongs to one repository - pass repo=")

        normalised = text.replace("\\", "/")
        sources = {str(a.get("source_file") or "") for _, a in graph.nodes(data=True)}
        matching = [
            s for s in sources if s and (s == normalised or s.endswith("/" + normalised))
        ]
        if matching:
            return self._nodes_in_files(graph, matching), f"file {matching[0]}"

        handle = self._handles_for(session).get(text)
        if handle:
            node_id = f"{handle[0]}{_compose.SEP}{handle[1]}"
            if node_id in graph:
                return [node_id], f"pack handle {text}"

        for query in (text, f"{text}()"):
            seed = adapter.resolve_seed(graph, query)
            if seed and seed in graph:
                return [str(seed)], f"symbol {graph.nodes[seed].get('label', seed)}"
        scored = _pack.score_nodes(graph, text, docs)
        if scored:
            return [scored[0][1]], f"best match for '{text}'"
        return [], "nothing matched"

    def _trace_context_multi(self, node_ids: list[str]):
        """Requirements and tests for composite ids, resolved in each member repo."""
        grouped: dict[str, list[str]] = {}
        for node_id in node_ids:
            repo_id, local = _compose.split_id(node_id)
            if repo_id:
                grouped.setdefault(repo_id, []).append(local)
        requirements: dict[str, str] = {}
        tests: dict[str, str] = {}
        for repo_id, local_ids in grouped.items():
            record = self.vault.get_repo(repo_id)
            member = self.store.get(repo_id, self._branch(record))
            if member is None:
                continue
            present = [n for n in local_ids if n in member]
            reqs, found = self._trace_context(record, present, member)
            for aid, title in reqs:
                requirements.setdefault(aid, f"{title} ({repo_id})".strip())
            for label, path in found:
                tests.setdefault(label, f"{repo_id}/{path}")
        return sorted(requirements.items()), sorted(tests.items())

    def _route_ref(
        self, ref: str, scope: Scope | None = None, session: str = _DEFAULT_SESSION
    ) -> tuple[RepoRecord | None, str]:
        """Which visible repository a source ref belongs to when no repo was given."""
        text = ref.strip()
        repos = {r.repo_id: r for r in self._records(scope)}
        handle = self._handles_for(session).get(text)
        if handle and handle[0] in repos:
            return repos[handle[0]], text
        if _compose.SEP in text:
            repo_id, local = _compose.split_id(text)
            if repo_id in repos:
                return repos[repo_id], local
        head, _, rest = text.replace("\\", "/").partition("/")
        if head in repos and rest:
            return repos[head], rest
        return None, text

    def impact(
        self,
        target: str,
        *,
        repo: str | None = None,
        depth: int = 2,
        budget_tokens: int = 1500,
        scope: Scope | None = None,
        session: str = _DEFAULT_SESSION,
    ) -> ImpactReport:
        """What a change touches: dependents, requirements at risk, tests to run."""
        if not target or not target.strip():
            raise GitlasError("target is empty - pass a symbol, a file, 'working-tree' or a..b")
        limits = self.config.limits
        multi = self._multi(repo, scope)
        if multi:
            graph, docs, freshness = self._composite_view(scope)
            seeds, seeded_from = self._impact_seeds_multi(graph, docs, target, scope, session)
        else:
            record = self._repo(repo, scope)
            graph = self._graph(record)
            freshness = self._freshness(record)
            seeds, seeded_from = self._impact_seeds(record, graph, target, scope, session)
        depth = _clamp(depth, 1, limits.max_depth)
        report = ImpactReport(target=target, seeded_from=seeded_from, freshness=freshness)

        if not adapter.capabilities()["affected_nodes"].ok:
            report.degraded = (
                "graphify's affected_nodes is unavailable in the installed version "
                "(see `gitlas doctor`); showing changed nodes only"
            )

        seed_set = set(seeds)
        best: dict[str, ImpactHit] = {}
        for seed in seeds:
            report.changed.append(self._hit(graph, seed, 0, "changed"))
            if report.degraded:
                continue
            for hit in adapter.affected_nodes(graph, seed, depth=depth):
                node_id = str(hit.node_id)
                if node_id in seed_set or node_id not in graph:
                    continue
                current = best.get(node_id)
                if current is None or hit.depth < current.depth:
                    best[node_id] = self._hit(graph, node_id, hit.depth, hit.via_relation)
        report.affected = sorted(best.values(), key=lambda h: (h.depth, h.label))
        touched = seeds + list(best)
        if multi:
            report.requirements, report.tests = self._trace_context_multi(touched)
        else:
            report.requirements, report.tests = self._trace_context(record, touched, graph)

        self._render_impact(report, _clamp(budget_tokens, limits.min_budget, limits.max_budget))
        return report

    def _render_impact(self, report: ImpactReport, budget: int) -> None:
        count = counter()
        fresh = report.freshness
        head = [
            f"# impact of: {report.target} (seeded from {report.seeded_from})",
            _pack.render_freshness(fresh),
        ]
        if report.degraded:
            head.append(f"# degraded: {report.degraded}")
        if not report.changed:
            head.append("# nothing in the graph matched this target")

        body: list[str] = []
        used = sum(count(line) + 1 for line in head)

        def emit(line: str) -> bool:
            nonlocal used
            cost = count(line) + 1
            if used + cost > budget:
                report.truncated = True
                return False
            body.append(line)
            used += cost
            return True

        # Requirements and tests first: they are what an agent acts on, and the most
        # expensive thing to lose to truncation.
        sections = (
            (
                "REQUIREMENTS AT RISK:",
                [f"  {aid}  {title}".rstrip() for aid, title in report.requirements],
            ),
            ("TESTS TO RUN:", [f"  {label} [{path}]" for label, path in report.tests]),
            ("CHANGED:", [f"  {h.label}{h.where()}" for h in report.changed]),
            (
                "AFFECTED:",
                [f"  d{h.depth} {h.label}{h.where()} via {h.via}" for h in report.affected],
            ),
        )
        for title, lines in sections:
            if not lines or report.truncated:
                continue
            if not emit(title):
                break
            for line in lines:
                if not emit(line):
                    break

        if report.truncated:
            body.append("# TRUNCATED by budget - raise budget_tokens or narrow the target")
        report.text = "\n".join(head) + "\n\n" + "\n".join(body)
        report.token_count = count_text(report.text).tokens

    # ---------------------------------------------------------------------- source

    def _resolve_ref(
        self, record: RepoRecord, graph, ref: str, session: str = _DEFAULT_SESSION
    ) -> tuple[str | None, int | None, str | None]:
        """(repo-relative path, line, error) for a handle, uid, symbol or path:line."""
        text = ref.strip()
        handle = self._handles_for(session).get(text)
        if handle and handle[0] == record.repo_id and handle[1] in graph:
            return self._node_location(graph, handle[1])

        if _UID.match(text):
            # Scoped to this repository: a uid from another repo used to resolve to *that*
            # repo's path and then be read relative to *this* repo's root -- at best the
            # wrong file, at worst a way round the scope.
            row = self.vault.conn.execute(
                "SELECT graphify_id, source_file FROM node_identity "
                "WHERE stable_uid = ? AND repo_id = ?",
                (text, record.repo_id),
            ).fetchone()
            if row is None:
                return None, None, "unknown stable_uid"
            if row["graphify_id"] in graph:
                return self._node_location(graph, row["graphify_id"])
            return row["source_file"], None, None

        if text in graph:
            return self._node_location(graph, text)

        for label in (text, f"{text}()"):
            for node_id, attrs in graph.nodes(data=True):
                if attrs.get("label") == label and attrs.get("source_file"):
                    return self._node_location(graph, str(node_id))

        match = _PATH_REF.match(text)
        if match:
            line = int(match.group("line")) if match.group("line") else None
            return match.group("path"), line, None
        return None, None, "could not resolve"

    @staticmethod
    def _node_location(graph, node_id: str) -> tuple[str | None, int | None, str | None]:
        attrs = graph.nodes[node_id]
        source = attrs.get("source_file")
        if not source:
            return None, None, "node has no source file (external dependency?)"
        found = _LINE.search(str(attrs.get("source_location") or ""))
        return str(source), int(found.group(1)) if found else None, None

    @staticmethod
    def _safe_path(root: Path, rel: str) -> Path | None:
        """Resolve `rel` inside `root`, refusing anything that escapes it.

        Refs come from an agent, and an agent's input can come from anywhere -- including
        text planted in the very repository being indexed. ``../../`` and absolute paths
        must not turn a snippet tool into a general file reader.
        """
        base = Path(root).resolve()
        try:
            candidate = (base / rel).resolve()
            relative = candidate.relative_to(base)
        except (ValueError, OSError):
            return None
        if ".git" in relative.parts or not candidate.is_file():
            return None
        return candidate

    def source(
        self,
        refs: list[str] | str,
        *,
        repo: str | None = None,
        max_lines: int = 80,
        context_lines: int = 3,
        scope: Scope | None = None,
        session: str = _DEFAULT_SESSION,
    ) -> SourceReport:
        """Source text for specific nodes -- the cheap alternative to reading whole files.

        Deliberately returns file content unmodified: it is exactly what an agent's own
        file-read tool would return, so there is no new exposure, and "sanitising" source
        code would corrupt it.
        """
        if scope is not None and not scope.allow_source:
            raise GitlasError(
                "source text is not available to your role - use the citations (file:line) "
                "in pack, trace and impact results, or ask for an answer instead"
            )
        if isinstance(refs, str):
            refs = [r for r in re.split(r"[,\s]+", refs) if r]
        limits = self.config.limits
        multi = self._multi(repo, scope)
        default = None if multi else self._repo(repo, scope)
        max_lines = _clamp(max_lines, 1, limits.max_source_lines)
        context_lines = _clamp(context_lines, 0, 20)

        snippets: list[SourceSnippet] = []
        for ref in list(refs)[: limits.max_refs]:
            record, ref_text = self._route_ref(ref, scope, session) if multi else (default, ref)
            if record is None:
                snippets.append(
                    SourceSnippet(
                        ref,
                        None,
                        error="ambiguous across repositories - use a pack handle, "
                        "<repo>/<path>, or pass repo=",
                    )
                )
                continue
            if scope is not None and not scope.permits_source(record.repo_id):
                snippets.append(
                    SourceSnippet(ref, None, error="source is not available for this repository")
                )
                continue
            graph = self._graph(record)
            rel, line, error = self._resolve_ref(record, graph, ref_text, session)
            if error or rel is None:
                snippets.append(SourceSnippet(ref, None, error=error or "could not resolve"))
                continue
            path = self._safe_path(record.root, rel)
            if path is None:
                snippets.append(
                    SourceSnippet(ref, rel, error="not a file inside the repository")
                )
                continue
            snippets.append(self._window(ref, rel, path, line, max_lines, context_lines))

        if len(refs) > limits.max_refs:
            snippets.append(
                SourceSnippet(
                    "...", None, error=f"only the first {limits.max_refs} refs are returned"
                )
            )
        report = SourceReport(snippets)
        report.token_count = count_text(report.render()).tokens
        return report

    @staticmethod
    def _window(
        ref: str, rel: str, path: Path, line: int | None, max_lines: int, context_lines: int
    ) -> SourceSnippet:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return SourceSnippet(ref, rel, error=f"unreadable: {exc}")
        if not lines:
            return SourceSnippet(ref, rel, 1, 1, "")

        anchor = min(max(line or 1, 1), len(lines))
        start = max(1, anchor - context_lines) if line else 1
        end = min(len(lines), anchor + max_lines - 1)

        # For a Python declaration, stop at the next declaration at the same or a
        # shallower indent. Returning only the function asked for is the whole point of
        # this tool; the following function is tokens nobody requested.
        decl = _PY_DECL.match(lines[anchor - 1]) if line else None
        if decl:
            indent = len(decl.group(1))
            for i in range(anchor, end):
                candidate = lines[i]
                stripped = candidate.strip()
                if not stripped:
                    continue
                if len(candidate) - len(candidate.lstrip()) <= indent and not stripped.startswith(
                    (")", "]", "}")
                ):
                    end = i
                    break

        body = "\n".join(lines[start - 1 : end])
        return SourceSnippet(ref, rel, start, end, body)


def _log(message: str) -> None:
    """Diagnostics go to stderr: stdout belongs to the MCP transport."""
    print(message, file=sys.stderr, flush=True)
