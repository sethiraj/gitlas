"""The MCP server: five tools over stdio, plus a background refresher.

A thin adapter. All behaviour lives in ``sdk.Gitlas``; all tool definitions live in
``tools.make_tools``. This file only binds them to a transport.

Two deliberate choices, both recorded in CONTEXT.md section 3:

* **Five tools, not graphify's ten.** Tool definitions are re-sent every turn, so a
  token-reduction tool with a bloated surface undoes its own work. Run this *instead of*
  ``graphify-mcp``, not alongside it.
* **No progressive disclosure.** Weir's search/describe/call meta-tools pay for
  themselves when proxying dozens of tools. At five they only add a round trip.

The server hosts the refresher because it is the long-lived process in the picture. Both
share one graph store, so a rebuild finished in the background is served on the next call
with no I/O on the read path -- and a build finished by some *other* process (a
``gitlas sync`` in a terminal) is noticed by its epoch and reloaded in the background too.
"""

from __future__ import annotations

import argparse
import logging
import sys

from gitlas.compat.probe import call_supported
from gitlas.surfaces.sdk import Gitlas
from gitlas.surfaces.tools import describe, make_tools

__all__ = ["INSTRUCTIONS", "build_server", "main", "server_class"]

INSTRUCTIONS = (
    "Gitlas is a git-native knowledge graph of this project's code, requirements and tests. "
    "Prefer gitlas_pack over grepping or reading files to find your way around; use "
    "gitlas_source for the exact lines you need. Every answer states how fresh the index is."
)


def server_class():
    """The high-level server class for whichever MCP SDK major is installed.

    mcp 2.x renamed ``FastMCP`` to ``MCPServer``; the decorator and ``run`` kept their
    shape. MCP clients speak the protocol, not the Python SDK, so supporting both majors
    costs two imports and saves every user from a pin -- the same stance CONTEXT.md takes
    toward graphify.
    """
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP

        return FastMCP
    except ImportError as exc:
        raise SystemExit(
            "the Gitlas MCP server needs the 'mcp' package: pip install 'gitlas[mcp]'"
        ) from exc


def build_server(g: Gitlas, *, context=None, sync=None, instructions: str = INSTRUCTIONS):
    """The five tools on an MCP server. `context` and `sync` are ``make_tools``'s hooks;
    the HTTPS server (``gitlas_server.api.mcp_routes``) passes both, stdio neither."""
    server = server_class()(name="gitlas", instructions=instructions)
    for fn in make_tools(g, context=context, sync=sync):
        # structured_output=False: mcp 2.x otherwise attaches an auto-generated output
        # schema to every tool. Measured at 157 tokens across the five -- about 20% of
        # the surface, re-sent every turn -- to describe a bare string. mcp 1.x's tool()
        # does not accept the argument, so call_supported drops it there.
        decorator = call_supported(
            server.tool, name=fn.__name__, description=describe(fn), structured_output=False
        )
        decorator(fn)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gitlas-mcp", description=__doc__.splitlines()[0])
    parser.add_argument("--home", help="Vault directory (default: $GITLAS_HOME or ~/.gitlas)")
    parser.add_argument(
        "--no-watch",
        action="store_true",
        help="Do not run the background refresher (answers may go stale).",
    )
    parser.add_argument("--interval", type=float, default=5.0, help="Refresher tick, seconds.")
    args = parser.parse_args(argv)

    # stdout is the MCP transport. Anything logged there corrupts the protocol stream.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    g = Gitlas(args.home)
    refresher = None
    if not args.no_watch:
        from gitlas.refresher import Refresher

        refresher = Refresher(
            g.settings, interval=args.interval, store=g.store, config=g.config
        )
        refresher.start()
    try:
        build_server(g).run("stdio")
    finally:
        if refresher is not None:
            refresher.stop()
        g.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
