"""G2-A acceptance: roles, Spaces, the SCM ceiling and token lifecycle, over real HTTP.

Two real repositories with a real cross-repo edge (billing imports acme-auth) are synced by
the worker. Each user is confined to a Space; the matrix test walks every role against
every route, and the isolation tests check that the edge between the Spaces is invisible
from both sides.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from gitlas_server import policy
from gitlas_server.api import create_app
from gitlas_server.controlplane.models import ApiToken, ScmAccess, now
from gitlas_server.policy import PolicyError, Role
from gitlas_server.worker import Worker, register_managed_repo
from tests.contract.test_m3b_crossrepo import AUTH_SESSION, BILLING_CHARGE, _make
from tests.server.conftest import TOKEN

pytestmark = pytest.mark.contract


def _sync_two_repos(runtime, tmp_path):
    auth = _make(
        tmp_path,
        "acme-auth",
        {
            "pyproject.toml": '[project]\nname = "acme-auth"\n',
            "src/acme_auth/__init__.py": "",
            "src/acme_auth/session.py": AUTH_SESSION,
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
    for repo in (auth, billing):
        register_managed_repo(runtime, str(repo.root), "main", actor="admin")
    worker = Worker(runtime)
    for _ in range(2):
        job = worker.run_once()
        assert job.status == "done", job.error


class World:
    """Users, Spaces and tokens for one test."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.tokens: dict[str, str] = {}
        with runtime.session() as s:
            self.auth = policy.create_space(s, "auth", "Auth", actor="t")
            self.billing = policy.create_space(s, "billing", "Billing", actor="t")
            policy.add_repo_to_space(s, self.auth, "acme-auth", actor="t")
            policy.add_repo_to_space(s, self.billing, "billing", actor="t")
            self.users = {
                login: policy.create_user(s, login, actor="t", admin=(login == "root"))
                for login in ("root", "dev", "viewer", "billing-viewer")
            }
            policy.grant(s, self.auth, self.users["dev"], Role.DEVELOPER, actor="t")
            policy.grant(s, self.auth, self.users["viewer"], Role.VIEWER, actor="t")
            policy.grant(s, self.billing, self.users["billing-viewer"], Role.VIEWER, actor="t")
            for login, space in (
                ("root", self.auth),
                ("dev", self.auth),
                ("viewer", self.auth),
                ("billing-viewer", self.billing),
            ):
                _, self.tokens[login] = policy.create_token(
                    s, user=self.users[login], space=space, name="t", actor="t"
                )

    def scm_read(self, login: str, repo_id: str, *, age: timedelta = timedelta(0)) -> None:
        """Stand-in for an SCM provider (G2-B) reporting read access."""
        with self.runtime.session() as s:
            s.merge(
                ScmAccess(
                    user_id=self.users[login].id, repo_id=repo_id, can_read=True,
                    checked_at=now() - age, provider="test",
                )
            )

    def headers(self, login: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[login]}"}


@pytest.fixture
def world(runtime, tmp_path):
    _sync_two_repos(runtime, tmp_path)
    return World(runtime)


@pytest.fixture
def client(server_config, world):
    with TestClient(create_app(server_config, background=False)) as c:
        yield c


# ------------------------------------------------------------------- policy matrix

EXPLORE = [
    ("/api/me", {}),
    ("/api/repos", {}),
    ("/api/dependencies", {}),
    ("/api/pack", {"q": "validate token"}),
    ("/api/trace", {"target": "REQ-1"}),
    ("/api/impact", {"target": "validate_token"}),
]
SOURCE = [("/api/source", {"refs": "src/acme_auth/session.py"})]
ADMIN = [
    ("/api/status", {}),
    ("/api/jobs", {}),
    ("/api/settings", {}),
    ("/api/secrets", {}),
    ("/api/audit", {}),
]
EXPECTED = {
    "viewer": {"explore": 200, "source": 403, "admin": 403},
    "dev": {"explore": 200, "source": 200, "admin": 403},
    "root": {"explore": 200, "source": 200, "admin": 200},
}


@pytest.mark.parametrize("login", sorted(EXPECTED))
def test_policy_matrix(client, world, login):
    world.scm_read(login, "acme-auth")
    for group, routes in (("explore", EXPLORE), ("source", SOURCE), ("admin", ADMIN)):
        for path, params in routes:
            response = client.get(path, params=params, headers=world.headers(login))
            assert response.status_code == EXPECTED[login][group], (login, path, response.text)


def test_me_reports_role_and_capabilities(client, world):
    me = client.get("/api/me", headers=world.headers("viewer")).json()
    assert me["role"] == "viewer" and me["space"] == "auth"
    assert "source" not in me["capabilities"] and "explore" in me["capabilities"]


# ----------------------------------------------------------------------- isolation


def test_spaces_cannot_see_each_other_through_the_cross_repo_edge(client, world):
    auth_side, billing_side = world.headers("dev"), world.headers("billing-viewer")
    operator = {"Authorization": f"Bearer {TOKEN}"}
    unscoped = client.get("/api/dependencies", headers=operator).json()
    assert [(d["from"], d["to"]) for d in unscoped] == [("billing", "acme-auth")], (
        "control: the edge must exist, or the isolation checks below prove nothing"
    )
    assert [r["repo_id"] for r in client.get("/api/repos", headers=auth_side).json()] == [
        "acme-auth"
    ]
    assert client.get("/api/dependencies", headers=auth_side).json() == []
    assert client.get("/api/dependencies", headers=billing_side).json() == []

    impact = client.get("/api/impact", params={"target": "validate_token"}, headers=auth_side)
    assert "billing" not in impact.text, "acme-auth's Space learned who depends on it"

    pack = client.get("/api/pack", params={"q": "validate the token when charging"},
                      headers=billing_side)
    assert "acme-auth" not in pack.text and "acme_auth/session" not in pack.text


def test_out_of_space_repo_is_unknown(client, world):
    response = client.get(
        "/api/pack", params={"q": "charge", "repo": "billing"}, headers=world.headers("dev")
    )
    assert response.status_code == 400
    assert "Known: acme-auth" in response.json()["detail"]


# ----------------------------------------------------------------------- SCM ceiling


def _source(client, world, login):
    return client.get(
        "/api/source", params={"refs": "src/acme_auth/session.py", "repo": "acme-auth"},
        headers=world.headers(login),
    ).json()["snippets"][0]


def test_developer_gets_no_source_until_the_scm_confirms_read(client, world):
    assert "not available for this repository" in _source(client, world, "dev")["error"]
    world.scm_read("dev", "acme-auth")
    assert "def validate_token" in _source(client, world, "dev")["text"]


def test_stale_scm_answer_is_not_trusted(client, world):
    world.scm_read("dev", "acme-auth", age=policy.SCM_ACCESS_TTL + timedelta(minutes=1))
    assert _source(client, world, "dev")["error"]


def test_ceiling_applies_to_admins_too(client, world):
    assert _source(client, world, "root")["error"]


def test_grant_reports_source_withheld(runtime, world):
    with runtime.session() as s:
        result = policy.grant(s, world.auth, world.users["dev"], Role.DEVELOPER, actor="t")
    assert result.source_withheld == {"acme-auth"}


def test_widened_viewer_needs_a_reason_and_still_meets_the_ceiling(runtime, client, world):
    with runtime.session() as s, pytest.raises(PolicyError, match="reason"):
        policy.grant(s, world.auth, world.users["viewer"], Role.VIEWER, actor="t",
                     allow_source=True)
    with runtime.session() as s:
        policy.grant(s, world.auth, world.users["viewer"], Role.VIEWER, actor="t",
                     allow_source=True, reason="QA lead, ticket OPS-12")
    assert _source(client, world, "viewer")["error"], "ceiling must still apply"
    world.scm_read("viewer", "acme-auth")
    assert "def validate_token" in _source(client, world, "viewer")["text"]


# --------------------------------------------------------------------- token lifecycle


def test_revoking_a_grant_disables_its_tokens_immediately(runtime, client, world):
    assert client.get("/api/me", headers=world.headers("dev")).status_code == 200
    with runtime.session() as s:
        policy.revoke(s, world.auth, world.users["dev"], actor="t")
    assert client.get("/api/me", headers=world.headers("dev")).status_code == 401


def test_disabled_user_is_locked_out(runtime, client, world):
    with runtime.session() as s:
        s.merge(world.users["dev"]).disabled = True
    assert client.get("/api/me", headers=world.headers("dev")).status_code == 401


def test_expired_and_revoked_tokens_fail(runtime, client, world):
    token_id = world.tokens["dev"].split("_")[1]
    with runtime.session() as s:
        s.get(ApiToken, token_id).expires_at = now() - timedelta(seconds=1)
    assert client.get("/api/me", headers=world.headers("dev")).status_code == 401

    viewer_id = world.tokens["viewer"].split("_")[1]
    with runtime.session() as s:
        assert policy.revoke_token(s, viewer_id, actor="t")
    assert client.get("/api/me", headers=world.headers("viewer")).status_code == 401


def test_a_narrowed_token_cannot_read_source(runtime, client, world):
    world.scm_read("dev", "acme-auth")
    with runtime.session() as s:
        _, narrow = policy.create_token(
            s, user=world.users["dev"], space=world.auth, name="ci", max_role=Role.VIEWER,
            actor="t",
        )
    response = client.get(
        "/api/source", params={"refs": "src/acme_auth/session.py"},
        headers={"Authorization": f"Bearer {narrow}"},
    )
    assert response.status_code == 403


def test_a_token_cannot_exceed_its_owner(runtime, world):
    with runtime.session() as s, pytest.raises(PolicyError, match="more than"):
        policy.create_token(s, user=world.users["viewer"], space=world.auth, name="x",
                            max_role=Role.DEVELOPER, actor="t")
    with runtime.session() as s, pytest.raises(PolicyError, match="no role"):
        policy.create_token(s, user=world.users["viewer"], space=world.billing, name="x",
                            actor="t")


@pytest.mark.parametrize(
    "bearer", ["", "gls_", "gls_abc", "gls_abc_def", "gls_" + "0" * 16 + "_x", "garbage"]
)
def test_malformed_tokens_are_401(client, bearer):
    response = client.get("/api/me", headers={"Authorization": f"Bearer {bearer}"})
    assert response.status_code == 401


def test_only_a_hash_of_the_secret_is_stored(runtime, world):
    token = world.tokens["dev"]
    with runtime.session() as s:
        row = s.get(ApiToken, token.split("_")[1])
        assert token.split("_", 2)[2] not in row.secret_hash


def test_grants_and_tokens_are_audited(client, world):
    audit_log = client.get("/api/audit", params={"limit": 100}, headers=world.headers("root"))
    actions = {e["action"] for e in audit_log.json()}
    assert {"space.create", "space.grant", "token.create", "user.create"} <= actions
    assert world.tokens["dev"] not in audit_log.text
