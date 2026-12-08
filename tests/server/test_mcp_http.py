"""G3 acceptance: MCP over HTTPS, driven as a client would drive it -- JSON-RPC over POST.

Uses the two-repository world from the RBAC suite (a real cross-repo edge, billing ->
acme-auth), so every isolation check below has a control showing there was something to
leak.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

pytest.importorskip("mcp")

from gitlas.surfaces.tools import TOOL_NAMES
from gitlas_server import policy
from gitlas_server.api import create_app
from gitlas_server.controlplane.models import Job, Setting
from tests.server.conftest import TOKEN
from tests.server.test_rbac import World, _sync_two_repos

pytestmark = pytest.mark.contract

PROTOCOL = "2025-06-18"
OPERATOR = f"Bearer {TOKEN}"


@pytest.fixture
def world(runtime, tmp_path):
    _sync_two_repos(runtime, tmp_path)
    return World(runtime)


@pytest.fixture
def client(server_config, world):
    with TestClient(create_app(server_config, background=False)) as c:
        yield c


def _headers(authorization: str | None, **extra: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL,
        **extra,
    }
    if authorization is not None:
        headers["Authorization"] = authorization
    return headers


def rpc(client, authorization, method, params=None, **extra):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=_headers(authorization, **extra))


def call(client, authorization, tool, **arguments) -> str:
    response = rpc(client, authorization, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return "\n".join(part["text"] for part in result["content"])


def bearer(world, login):
    return f"Bearer {world.tokens[login]}"


# ------------------------------------------------------------------------ protocol


def test_initialize_and_the_five_tools(client, world):
    init = rpc(client, bearer(world, "dev"), "initialize", {
        "protocolVersion": PROTOCOL, "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    })
    assert init.status_code == 200
    assert init.json()["result"]["serverInfo"]["name"] == "gitlas"

    tools = rpc(client, bearer(world, "dev"), "tools/list").json()["result"]["tools"]
    assert tuple(t["name"] for t in tools) == TOOL_NAMES
    # The token budget of the surface (CONTEXT.md): no auto-generated output schemas.
    assert all("outputSchema" not in t for t in tools)


def test_the_event_stream_is_not_offered(client, world):
    response = client.get("/mcp", headers=_headers(bearer(world, "dev")))
    assert response.status_code == 405


# ------------------------------------------------------------------ authentication


@pytest.mark.parametrize("authorization", [None, "Bearer ", "Basic abc", "Bearer gls_x_y"])
def test_without_a_valid_token_nothing_is_dispatched(client, authorization):
    response = rpc(client, authorization, "tools/list")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert "tools" not in response.text


def test_a_browser_session_cookie_is_not_a_credential(client, world):
    client.cookies.set("__Host-gitlas-session", "anything")
    assert rpc(client, None, "tools/list").status_code == 401


def test_a_revoked_token_stops_working_at_once(runtime, client, world):
    assert rpc(client, bearer(world, "dev"), "tools/list").status_code == 200
    token_id = world.tokens["dev"].split("_")[1]
    with runtime.session() as s:
        assert policy.revoke_token(s, token_id, actor="t")
    assert rpc(client, bearer(world, "dev"), "tools/list").status_code == 401


def test_a_web_page_cannot_call_the_tools(runtime, client, world):
    evil = rpc(client, bearer(world, "dev"), "tools/list", Origin="https://evil.example")
    assert evil.status_code == 403

    # With no public URL configured every Origin is foreign; once set, it alone is accepted.
    with runtime.session() as s:
        s.merge(Setting(key="server", value={"public_url": "https://gitlas.example.com"},
                        updated_by="t"))
    own = rpc(client, bearer(world, "dev"), "tools/list", Origin="https://gitlas.example.com")
    assert own.status_code == 200
    port = rpc(client, bearer(world, "dev"), "tools/list", Origin="https://gitlas.example.com:8443")
    assert port.status_code == 403


# ----------------------------------------------------------------------- isolation


def test_each_token_sees_only_its_space(client, world):
    control = call(client, OPERATOR, "gitlas_repos")
    assert "acme-auth" in control and "billing" in control, "control: both repos exist"

    auth_side = call(client, bearer(world, "dev"), "gitlas_repos")
    assert "acme-auth" in auth_side and "billing" not in auth_side

    billing_side = call(client, bearer(world, "billing-viewer"), "gitlas_repos")
    assert "billing" in billing_side and "acme-auth" not in billing_side

    impact = call(client, bearer(world, "dev"), "gitlas_impact", target="validate_token")
    assert "billing" not in impact, "acme-auth's Space learned who depends on it"

    pack = call(client, bearer(world, "billing-viewer"), "gitlas_pack",
                question="validate the token when charging")
    assert "acme_auth/session" not in pack

    hidden = call(client, bearer(world, "dev"), "gitlas_pack", question="charge", repo="billing")
    assert hidden.startswith("error:") and "Known: acme-auth" in hidden


def test_concurrent_callers_never_see_each_others_scope(client, world):
    """The caller travels in a context variable; prove it does not leak between requests."""

    def repos(login):
        return login, call(client, bearer(world, login), "gitlas_repos")

    logins = ["dev", "billing-viewer"] * 12
    with ThreadPoolExecutor(max_workers=8) as pool:
        for login, text in pool.map(repos, logins):
            leaked = "billing" if login == "dev" else "acme-auth"
            assert leaked not in text, (login, text)


# ---------------------------------------------------------------- source & handles


def _source(client, world, login):
    return call(client, bearer(world, login), "gitlas_source",
                refs=["src/acme_auth/session.py"], repo="acme-auth")


def test_source_follows_role_and_the_scm_ceiling(client, world):
    assert "def validate_token" not in _source(client, world, "viewer")
    assert "not available" in _source(client, world, "dev")
    world.scm_read("dev", "acme-auth")
    assert "def validate_token" in _source(client, world, "dev")


def test_pack_handles_belong_to_the_token(client, world):
    world.scm_read("dev", "acme-auth")
    world.scm_read("root", "acme-auth")
    pack = call(client, bearer(world, "dev"), "gitlas_pack", question="validate token")
    assert "n1" in pack
    mine = call(client, bearer(world, "dev"), "gitlas_source", refs=["n1"])
    assert "validate_token" in mine
    theirs = call(client, bearer(world, "root"), "gitlas_source", refs=["n1"])
    assert "validate_token" not in theirs, "a handle resolved in another token's session"


# ---------------------------------------------------------------------------- sync


def _sync_jobs(runtime):
    with runtime.session() as s:
        return [(j.payload["repo_id"], j.requested_by)
                for j in s.scalars(select(Job).where(Job.kind == "sync", Job.status == "queued"))]


def test_sync_queues_a_worker_job_and_never_rebuilds_in_the_api(runtime, client, world):
    before = _sync_jobs(runtime)
    text = call(client, bearer(world, "dev"), "gitlas_repos", action="sync", wait=True)
    assert "queued a re-index of acme-auth" in text and "wait=true is not available" in text
    added = [j for j in _sync_jobs(runtime) if j not in before]
    assert [repo for repo, _ in added] == ["acme-auth"], "only the caller's Space is queued"
    assert added[0][1].startswith("dev"), added

    again = call(client, bearer(world, "dev"), "gitlas_repos", action="sync")
    assert "queued" in again
    assert len(_sync_jobs(runtime)) == len(before) + 1, "a queued twin is reused"


def test_viewers_cannot_queue_and_hidden_repos_cannot_be_named(runtime, client, world):
    before = _sync_jobs(runtime)
    refused = call(client, bearer(world, "viewer"), "gitlas_repos", action="sync")
    assert refused.startswith("error:") and "re-index" in refused
    hidden = call(client, bearer(world, "dev"), "gitlas_repos", action="sync", repo="billing")
    assert hidden.startswith("error:")
    assert _sync_jobs(runtime) == before
