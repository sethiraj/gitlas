"""M3-A acceptance: the SDK, a real MCP stdio session, and the LangChain adapter.

The MCP test launches the server exactly as a client would -- a subprocess speaking
JSON-RPC over stdio -- because that is the only way to catch stdout pollution, schema
generation surprises and SDK-major differences, all of which a mocked transport hides.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

from gitlas import sync as _sync
from gitlas.surfaces.sdk import Gitlas, GitlasError
from gitlas.surfaces.tools import TOOL_NAMES
from gitlas.tokens import count_text
from tests.contract.test_m2_traceability import sdlc  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.contract

#: The whole five-tool surface, serialised as a client receives it. CONTEXT.md's reason
#: for five tools instead of ten is this number; the test keeps the decision honest.
#: Measured at 613 tokens (2026-09-15, mcp 2.2.0) once auto output schemas were disabled;
#: the budget leaves headroom for small wording changes, not for a sixth tool.
TOOL_DEFINITION_BUDGET = 800


@pytest.fixture
def indexed(tmp_path, sdlc):  # noqa: F811
    home = tmp_path / "home"
    g = Gitlas(home)
    record = g.vault.add_repo(sdlc.root)
    _sync.sync_repo(g.vault, record.repo_id)
    yield g, sdlc, record.repo_id, home
    g.close()


# ------------------------------------------------------------------------------ SDK


def test_pack_carries_freshness_and_mints_handles(indexed):
    g, _, _, _ = indexed
    pack = g.pack("validate token")
    assert pack.refs, "expected at least one node"
    assert pack.freshness.get("indexed_sha"), "invariant 3: every answer carries freshness"
    assert "# index:" in pack.render()


def test_source_follows_a_pack_handle_to_the_real_lines(indexed):
    g, _, _, _ = indexed
    pack = g.pack("validate_token")
    handle = next(r.handle for r in pack.refs if r.label == "validate_token()")
    report = g.source([handle])
    snip = report.snippets[0]
    assert snip.error is None, snip.error
    assert "def validate_token" in snip.text
    assert "def token_expired" not in snip.text, "window should stop at the next declaration"


def test_source_refuses_to_leave_the_repository(indexed):
    g, _, _, _ = indexed
    snip = g.source(["../../../../windows/win.ini"]).snippets[0]
    assert snip.error and not snip.text


def test_trace_via_the_sdk(indexed):
    g, _, _, _ = indexed
    view = g.trace("REQ-1")
    assert any(h.label == "validate_token()" for h in view.implementations)
    coverage = g.trace()
    assert "REQ-3" in coverage.render()


def test_impact_names_requirements_at_risk_and_tests_to_run(indexed):
    g, _, _, _ = indexed
    report = g.impact("validate_token")
    assert report.changed, report.render()
    assert "REQ-1" in {aid for aid, _ in report.requirements}, report.render()
    assert any("test_validate_token" in label for label, _ in report.tests), report.render()
    assert "TESTS TO RUN:" in report.render()


def test_impact_of_uncommitted_work(indexed):
    g, repo, _, _ = indexed
    path = repo.root / "src" / "auth" / "session.py"
    path.write_text(path.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    report = g.impact("working-tree")
    assert "uncommitted" in report.seeded_from
    assert report.changed
    assert "REQ-1" in {aid for aid, _ in report.requirements}


def test_sync_without_wait_queues_instead_of_blocking(indexed):
    g, _, repo_id, _ = indexed
    message = g.sync(wait=False)
    assert message.startswith("queued")
    queued = g.settings.queue_path.read_text(encoding="utf-8")
    assert repo_id in queued


def test_calls_without_repo_span_repos_but_commit_ranges_need_one(indexed, repo):
    """M3-B contract: with several repos, omitting repo= spans all of them.

    The one exception is a commit range, which only means something inside a single
    repository -- that must still be an actionable error rather than a guess.
    """
    g, _, repo_id, _ = indexed
    g.vault.add_repo(repo.root)

    spanning = g.pack("validate token")
    assert spanning.refs, "an unscoped call must answer across repositories"
    assert "across" in spanning.render().splitlines()[1]

    assert g.pack("validate token", repo=repo_id).refs
    with pytest.raises(GitlasError, match="pass repo="):
        g.impact("HEAD~1..HEAD")
    with pytest.raises(GitlasError, match="no single repository matches"):
        g.pack("validate token", repo="nonexistent")


# ------------------------------------------------------------------------------ MCP


def _run(coro):
    return asyncio.run(coro)


async def _session(home, calls):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "gitlas.surfaces.mcp_server", "--home", str(home), "--no-watch"],
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return await calls(session)


def _text(result) -> str:
    return "\n".join(getattr(item, "text", "") for item in result.content)


def test_mcp_server_exposes_exactly_the_five_tools_within_budget(indexed):
    _, _, _, home = indexed

    async def calls(session):
        return (await session.list_tools()).tools

    tools = _run(_session(home, calls))
    assert sorted(t.name for t in tools) == sorted(TOOL_NAMES)

    serialised = json.dumps(
        [t.model_dump(mode="json", exclude_none=True) for t in tools], separators=(",", ":")
    )
    cost = count_text(serialised).tokens
    assert cost <= TOOL_DEFINITION_BUDGET, (
        f"the tool surface costs {cost} tokens per turn (budget {TOOL_DEFINITION_BUDGET})"
    )
    assert '"output_schema"' not in serialised and '"outputSchema"' not in serialised, (
        "an auto-generated output schema crept back in; it cost ~157 tokens per turn "
        "to describe a plain string"
    )

    # mcp 2.x renamed inputSchema -> input_schema; read whichever the SDK provides.
    schemas = {
        t.name: getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
        for t in tools
    }
    assert "question" in schemas["gitlas_pack"]["properties"]
    assert "question" in schemas["gitlas_pack"].get("required", [])


def test_mcp_round_trip_answers_with_freshness(indexed):
    _, _, _, home = indexed

    async def calls(session):
        pack = await session.call_tool("gitlas_pack", {"question": "validate token"})
        trace = await session.call_tool("gitlas_trace", {"target": "REQ-1"})
        bad = await session.call_tool("gitlas_source", {"refs": ["../../secret"]})
        return _text(pack), _text(trace), _text(bad)

    pack, trace, bad = _run(_session(home, calls))
    assert "# index:" in pack and "validate_token" in pack
    assert "validate_token()" in trace
    assert "not a file inside the repository" in bad or "could not resolve" in bad


# ------------------------------------------------------------------------ LangChain


def test_langchain_tools_share_the_same_schemas(indexed):
    pytest.importorskip("langchain_core")
    from gitlas.surfaces.frameworks import as_langchain_tools

    g, _, _, _ = indexed
    tools = {t.name: t for t in as_langchain_tools(g)}
    assert set(tools) == set(TOOL_NAMES)
    assert "question" in tools["gitlas_pack"].args
    answer = tools["gitlas_trace"].invoke({"target": "REQ-1"})
    assert "validate_token()" in answer
