"""What a caller is allowed to see.

A ``Scope`` is the core's half of access control. The server decides *who* the caller
is and which Space they are acting in; the core only needs the consequence: a set of
repositories and whether source text may be returned.

Enforcement lives in the core, not the UI, on purpose. Traces, cross-repo links and
impact reports can reveal a repository through an edge even when the repository itself
is never listed. Filtering at the edge of every SDK entry point is the only place that
catches all of those at once. A repository outside the scope behaves exactly as if it
did not exist -- including in error messages, which must not confirm its existence.

``Scope()`` with no arguments is unrestricted. That is what local, single-user use has
always had, so every existing caller keeps its behaviour.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

__all__ = ["Scope"]


@dataclass(frozen=True)
class Scope:
    #: Repository ids the caller may see. None means every repository in the vault.
    repos: frozenset[str] | None = None
    #: Whether raw source text may be returned (``source``, and source fed to an answer
    #: model). Viewers get citations -- symbol, file:line, requirement ids -- not code.
    allow_source: bool = True
    #: Whether the caller's own uncommitted work may be inspected. Never true on a
    #: server, where the working tree is the server's managed clone, not the caller's.
    allow_worktree: bool = True
    #: Repositories whose source may be returned, when narrower than `repos`. Source
    #: access is decided per repository on a server (it must not exceed what the caller
    #: can read on the SCM), while seeing a repository's graph is decided per Space.
    #: None means every repository in `repos`, subject to `allow_source`.
    source_repos: frozenset[str] | None = None

    @classmethod
    def of(
        cls,
        repos: Iterable[str],
        *,
        allow_source: bool = True,
        allow_worktree: bool = False,
        source_repos: Iterable[str] | None = None,
    ) -> Scope:
        """A scope limited to `repos`. Restricted scopes default to no worktree access."""
        return cls(
            frozenset(repos),
            allow_source=allow_source,
            allow_worktree=allow_worktree,
            source_repos=frozenset(source_repos) if source_repos is not None else None,
        )

    @property
    def restricted(self) -> bool:
        return self.repos is not None

    def permits(self, repo_id: str | None) -> bool:
        return self.repos is None or (repo_id is not None and repo_id in self.repos)

    def permits_source(self, repo_id: str | None) -> bool:
        if not self.allow_source or not self.permits(repo_id):
            return False
        return self.source_repos is None or repo_id in self.source_repos
