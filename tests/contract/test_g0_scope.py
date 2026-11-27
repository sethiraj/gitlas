"""G0 acceptance: a Scope hides a repository completely, on every entry point.

Two real repositories with a real cross-repo edge (billing -> acme-auth). A caller scoped
to billing must not be able to learn acme-auth exists: not from a pack, an impact
report, a trace, the dependency list, a source ref, or an error message.
"""

from __future__ import annotations

import pytest

from gitlas import sync as _sync
from gitlas.scope import Scope
from gitlas.settings import GitlasConfig
from gitlas.surfaces.sdk import Gitlas, GitlasError
from gitlas.surfaces.tools import make_tools
from tests.contract.test_m3b_crossrepo import AUTH_SESSION, BILLING_CHARGE, _make

pytestmark = pytest.mark.contract

BILLING_ONLY = Scope.of(["billing"])
AUTH_ONLY = Scope.of(["acme-auth"])


def _repos(tmp_path):
    auth = _make(
        tmp_path,
        "acme-auth",
        {
            "pyproject.toml": '[project]\nname = "acme-auth"\n',
            "src/acme_auth/__init__.py": "",
            "src/acme_auth/session.py": AUTH_SESSION,
            "docs/requirements/REQ-1.md": "---\ntype: requirement\nid: REQ-1\n"
            "title: Users must authenticate\n---\n# REQ-1\n",
        },
        "REQ-1: token validation",
    )
    billing = _make(
        tmp_path,
        "billing",
        {
            "pyproject.toml": '[project]\nname = "billing"\ndependencies = ["acme-auth"]\n',
            "src/billing/__init__.py": "",
            "src/billing/charge.py": BILLING_CHARGE,
        },
        "charge using acme-auth",
    )
    return auth, billing


def _open(tmp_path, config: GitlasConfig | None = None) -> Gitlas:
    auth, billing = _repos(tmp_path)
    g = Gitlas(tmp_path / "home", config=config)
    for repo in (auth, billing):
        record = g.vault.add_repo(repo.root)
        _sync.sync_repo(g.vault, record.repo_id)
    g.link()
    return g


@pytest.fixture
def g(tmp_path):
    gitlas = _open(tmp_path)
    yield gitlas
    gitlas.close()


# ------------------------------------------------------------------ isolation


def test_unscoped_caller_still_sees_both_repositories(g):
    """Control: the leak tests below mean nothing unless the edge exists unscoped."""
    assert [(s, d) for s, d, _ in g.dependencies()] == [("billing", "acme-auth")]
    assert "acme-auth" in g.impact("validate_token").render()


def test_scoped_repo_listing_and_dependencies_hide_the_other_repo(g):
    assert [s.repo_id for s in g.repos(scope=BILLING_ONLY)] == ["billing"]
    assert g.dependencies(scope=BILLING_ONLY) == []
    assert g.dependencies(scope=AUTH_ONLY) == []


def test_out_of_scope_repo_is_indistinguishable_from_an_unknown_one(g):
    with pytest.raises(GitlasError) as hidden:
        g.pack("validate token", repo="acme-auth", scope=BILLING_ONLY)
    with pytest.raises(GitlasError) as unknown:
        g.pack("validate token", repo="no-such-repo", scope=BILLING_ONLY)
    # The caller's own input is echoed back; the point is that nothing else differs.
    assert "Known: billing" in str(hidden.value)
    assert str(hidden.value).replace("acme-auth", "X") == str(unknown.value).replace(
        "no-such-repo", "X"
    )


def test_pack_and_impact_never_cross_the_scope(g):
    pack = g.pack("how is the bearer token validated when charging", scope=BILLING_ONLY)
    assert "acme-auth" not in pack.render()
    assert "acme-auth" not in g.impact("charge", scope=BILLING_ONLY).render()
    # The reverse direction: acme-auth's scope must not learn who depends on it.
    assert "billing" not in g.impact("validate_token", scope=AUTH_ONLY).render()


def test_trace_respects_scope(g):
    assert "acme-auth" not in g.trace("REQ-1", scope=BILLING_ONLY).render()
    assert "validate_token" in g.trace("REQ-1", scope=AUTH_ONLY).render()


def test_composites_are_cached_per_scope(g):
    a, _, _ = g._composite_view(BILLING_ONLY)
    b, _, _ = g._composite_view(AUTH_ONLY)
    assert a is not b
    assert g._composite_view(BILLING_ONLY)[0] is a, "alternating scopes must not rebuild"


# ------------------------------------------------------------------ source + worktree


def test_source_is_refused_without_permission(g):
    viewer = Scope.of(["billing"], allow_source=False)
    with pytest.raises(GitlasError, match="not available to your role"):
        g.source("src/billing/charge.py", repo="billing", scope=viewer)
    assert "def charge" in g.source("src/billing/charge.py", repo="billing").render()


def test_uid_from_another_repo_does_not_resolve(g):
    uid = g.vault.conn.execute(
        "SELECT stable_uid FROM node_identity WHERE repo_id = 'acme-auth' "
        "AND label = 'validate_token()'"
    ).fetchone()["stable_uid"]
    out = g.source(uid, repo="billing").render()
    assert "def validate_token" not in out


def test_worktree_impact_is_refused_for_restricted_scopes(g):
    with pytest.raises(GitlasError, match="working tree"):
        g.impact("working-tree", repo="billing", scope=BILLING_ONLY)


def test_server_mode_refuses_worktree_impact(tmp_path):
    g = _open(tmp_path, GitlasConfig(server_mode=True))
    try:
        with pytest.raises(GitlasError, match="working tree"):
            g.impact("working-tree", repo="billing")
        assert g.repos()  # freshness without pending counts still works
    finally:
        g.close()


# ------------------------------------------------------------------ sessions


def test_pack_handles_are_per_session(g):
    alice = g.pack("validate token", repo="acme-auth", session="alice")
    handle = alice.refs[0].handle
    assert g._handles_for("alice").get(handle)
    assert g._handles_for("bob") == {}
    # Bob's handle namespace is empty, so Alice's "n1" cannot be read through his session.
    out = g.source(handle, repo="acme-auth", session="bob").render()
    assert "def validate_token" not in out
    assert "def validate_token" in g.source(handle, repo="acme-auth", session="alice").render()


def test_tools_take_scope_and_session_from_context(g):
    calls = {"scope": BILLING_ONLY, "session": "agent-1"}
    tools = {t.__name__: t for t in make_tools(g, context=lambda: dict(calls))}
    assert "acme-auth" not in tools["gitlas_repos"]()
    tools["gitlas_pack"]("charge")
    assert g._handles_for("agent-1")
    assert g._handles_for("default") == {}


# ------------------------------------------------------------------ removal


def test_remove_repo_leaves_nothing_behind(g):
    graphs = g.settings.repo_dir("acme-auth")
    assert graphs.exists()
    g.vault.remove_repo("acme-auth")
    conn = g.vault.conn
    for table in ("node_identity", "node_docs", "artifacts", "files", "commits"):
        count = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE repo_id = 'acme-auth'")
        assert count.fetchone()[0] == 0, table
    traces = conn.execute("SELECT COUNT(*) FROM trace_edges WHERE repo_id = 'acme-auth'")
    assert traces.fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM xrepo_edges WHERE src_repo = 'acme-auth' OR dst_repo = 'acme-auth'"
    ).fetchone()[0] == 0
    assert not graphs.exists()
    assert [s.repo_id for s in g.repos()] == ["billing"]
