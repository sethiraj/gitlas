"""The five agent-facing tools, defined once.

MCP and LangChain both build their tool schemas from these functions' type hints and
docstrings, so the two surfaces cannot drift apart: change a parameter here and both
change together.

The docstrings ARE the tool descriptions an agent sees, and tool definitions are re-sent
on every turn. Every word here costs tokens in every conversation that loads Gitlas,
which is why they are short -- and why ``describe()`` collapses their wrapping before any
client sees them. ``tests/contract/test_m3_surface.py`` measures the whole surface and
fails if it grows past its budget.

This module deliberately does not use ``from __future__ import annotations``: schema
generators resolve these hints at runtime, and string annotations on closures are a
reliable way to get an unhelpful ``{}`` schema instead.
"""

import functools
import traceback
from collections.abc import Callable

from gitlas.surfaces.sdk import Gitlas, GitlasError, _log

__all__ = ["TOOL_NAMES", "describe", "make_tools"]

TOOL_NAMES = ("gitlas_pack", "gitlas_trace", "gitlas_impact", "gitlas_source", "gitlas_repos")


def describe(fn: Callable[..., str]) -> str:
    """A tool's description as a client should receive it: one line, no indentation."""
    return " ".join((fn.__doc__ or "").split())


def _guard(fn: Callable[..., str]) -> Callable[..., str]:
    """Turn failures into text an agent can read and act on.

    Raising would surface as an opaque protocol error in some clients and abort the loop
    in some frameworks. An actionable sentence is more useful to the model either way.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except GitlasError as exc:
            return f"error: {exc}"
        except Exception as exc:  # unexpected: keep the details on stderr, not in the chat
            _log(traceback.format_exc())
            return f"error: internal failure ({type(exc).__name__}: {exc}). See the server log."

    return wrapper


def make_tools(
    g: Gitlas,
    context: Callable[[], dict] | None = None,
    sync: Callable[[str | None, bool], str] | None = None,
) -> list[Callable[..., str]]:
    """Bind the five tools to one ``Gitlas`` instance.

    `context()` returns the caller's ``scope`` and ``session`` for the current call. A
    server derives both from the authenticated token; local use omits it and gets an
    unrestricted scope and one session -- exactly the behaviour before access control.

    `sync(repo, wait)` replaces the local re-index. A server passes one that queues a job
    for its worker, because the API process must never write the vault (invariant 8).
    """

    def ctx() -> dict:
        return context() if context is not None else {"scope": None, "session": "default"}

    @_guard
    def gitlas_pack(question: str, repo: str | None = None, budget_tokens: int = 1500) -> str:
        """Compact context for a question about the codebase: the most relevant symbols
        with file:line and how they connect, within a token budget. Use this before
        grepping or reading files. Follow up on a node with gitlas_source(refs=["n3"])."""
        return g.pack(question, repo=repo, budget_tokens=budget_tokens, **ctx()).render()

    @_guard
    def gitlas_trace(target: str | None = None, repo: str | None = None) -> str:
        """Requirement traceability. target="REQ-12" returns the code implementing it and
        the tests covering it; target=a symbol returns the requirement it exists for; no
        target lists requirements with no implementation or no test."""
        return g.trace(target, repo=repo, scope=ctx()["scope"]).render()

    @_guard
    def gitlas_impact(target: str, repo: str | None = None, depth: int = 2) -> str:
        """Blast radius of a change: dependents, requirements at risk, and tests to run.
        target is a symbol, a file path, "working-tree" for uncommitted edits, or a
        commit range "a..b"."""
        return g.impact(target, repo=repo, depth=depth, **ctx()).render()

    @_guard
    def gitlas_source(refs: list[str], repo: str | None = None, max_lines: int = 80) -> str:
        """Source text for specific nodes, far cheaper than reading whole files. refs are
        handles from the last gitlas_pack (e.g. "n3"), symbol names, or "path:L42"."""
        return g.source(refs, repo=repo, max_lines=max_lines, **ctx()).render()

    @_guard
    def gitlas_repos(action: str = "list", repo: str | None = None, wait: bool = False) -> str:
        """List indexed repositories and how fresh each graph is (action="list"), or
        request a re-index (action="sync"; queued by default, wait=true blocks until
        done)."""
        if action == "sync":
            if sync is not None:
                return sync(repo, wait)
            return g.sync(repo, wait=wait, scope=ctx()["scope"])
        if action != "list":
            return 'error: action must be "list" or "sync"'
        statuses = g.repos(scope=ctx()["scope"])
        if not statuses:
            return "no repositories registered - run `gitlas add <path>`"
        return "\n".join(s.render() for s in statuses)

    return [gitlas_pack, gitlas_trace, gitlas_impact, gitlas_source, gitlas_repos]
