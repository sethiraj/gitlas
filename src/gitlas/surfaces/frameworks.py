"""Gitlas tools for agent frameworks, without an MCP process in between.

A LangGraph agent written in Python can call the library directly; forcing it through an
MCP subprocess would add a process boundary and a JSON-RPC round trip for nothing. The
tools come from ``tools.make_tools``, the same functions the MCP server registers, so the
schemas an agent sees are identical on both paths.

CrewAI is intentionally not given a bespoke adapter here: it consumes MCP servers
natively, so ``gitlas serve`` is the supported route, and an untested wrapper around a
fast-moving framework API would be worse than none.
"""

from __future__ import annotations

from gitlas.surfaces.sdk import Gitlas
from gitlas.surfaces.tools import describe, make_tools

__all__ = ["as_langchain_tools"]


def as_langchain_tools(g: Gitlas | None = None) -> list:
    """The five Gitlas tools as LangChain ``StructuredTool`` objects.

    >>> from langgraph.prebuilt import create_react_agent
    >>> agent = create_react_agent(model, as_langchain_tools())
    """
    try:
        from langchain_core.tools import StructuredTool
    except ImportError as exc:
        raise ImportError(
            "as_langchain_tools needs langchain-core: pip install 'gitlas[langchain]'"
        ) from exc

    g = g or Gitlas()
    return [
        StructuredTool.from_function(func=fn, name=fn.__name__, description=describe(fn))
        for fn in make_tools(g)
    ]
