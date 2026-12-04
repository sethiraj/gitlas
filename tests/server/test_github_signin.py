"""G2-B acceptance: GitHub sign-in, sessions, the SCM read checks and webhooks.

GitHub is replaced by ``FakeGitHub``, an httpx transport that implements the handful of
endpoints Gitlas calls and checks what a real GitHub would check (PKCE verifier, bearer
tokens). Everything else -- routes, cookies, the worker, the database -- is real.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from gitlas_server import policy, scmaccess
from gitlas_server.api import create_app
from gitlas_server.controlplane.models import (
    AuditEvent,
    Job,
    ManagedRepo,
    ScmAccess,
    ScmIdentity,
    Secret,
    Setting,
    Space,
    User,
    WebSession,
    now,
)
from gitlas_server.scm import github
from gitlas_server.scm.base import ReadAnswer, RepoRef, TokenBundle, parse_repo_url
from gitlas_server.scm.github import interpret_event, pkce_challenge, verify_signature
from gitlas_server.signin import CSRF_HEADER, SESSION_COOKIE, STATE_COOKIE
from gitlas_server.worker import Worker

BASE = "https://testserver"
WEBHOOK_SECRET = "fake-webhook-secret-for-tests-0123456789"
ALICE = ("101", "alice")
MALLORY = ("666", "mallory")


class FakeGitHub:
    """Just enough of github.com and api.github.com."""

    def __init__(self) -> None:
        self.codes: dict[str, tuple[str, str]] = {}  # code -> (account id, PKCE challenge)
        self.accounts: dict[str, dict] = {
            ALICE[0]: {"id": int(ALICE[0]), "login": ALICE[1], "name": "Alice"},
            MALLORY[0]: {"id": int(MALLORY[0]), "login": MALLORY[1], "name": None},
        }
        self.tokens: dict[str, str] = {}  # access token -> account id
        self.refresh_tokens: dict[str, str] = {}
        self.readable: dict[tuple[str, str], bool] = {}  # (account id, "o/r") -> bool
        self.repo_status: dict[str, int] = {}  # "o/r" -> forced HTTP status
        self.orgs: dict[tuple[str, str], str] = {}  # (account id, org) -> state
        self.org_status: int | None = None
        self.expires_in: int | None = None
        self.calls: list[str] = []
        self._n = 0

    def code_for(self, account_id: str, challenge: str) -> str:
        self._n += 1
        code = f"code-{self._n}"
        self.codes[code] = (account_id, challenge)
        return code

    def _issue(self, account_id: str) -> dict:
        self._n += 1
        token = f"fake-gh-access-{self._n}"
        self.tokens[token] = account_id
        body = {"access_token": token, "token_type": "bearer"}
        if self.expires_in is not None:
            refresh = f"fake-gh-refresh-{self._n}"
            self.refresh_tokens[refresh] = account_id
            body |= {"expires_in": self.expires_in, "refresh_token": refresh,
                     "refresh_token_expires_in": 15_000_000}
        return body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url.host}{url.path}")
        if url.host == "github.com" and url.path == "/login/oauth/access_token":
            form = parse_qs(request.content.decode())
            field = {k: v[0] for k, v in form.items()}
            assert field["client_secret"] == "fake-client-secret-for-tests-0123456789"
            if field.get("grant_type") == "refresh_token":
                account = self.refresh_tokens.pop(field["refresh_token"], None)
                if account is None:
                    return httpx.Response(200, json={"error": "bad_refresh_token"})
                return httpx.Response(200, json=self._issue(account))
            account, challenge = self.codes.pop(field["code"], (None, None))
            if account is None or pkce_challenge(field["code_verifier"]) != challenge:
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json=self._issue(account))

        assert url.host == "api.github.com", url
        auth = request.headers.get("authorization", "")
        account = self.tokens.get(auth.removeprefix("Bearer "))
        if account is None:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if url.path == "/user":
            return httpx.Response(200, json=self.accounts[account])
        if url.path.startswith("/user/memberships/orgs/"):
            if self.org_status:
                return httpx.Response(self.org_status)
            state = self.orgs.get((account, url.path.rsplit("/", 1)[1]))
            return httpx.Response(200, json={"state": state}) if state else httpx.Response(404)
        if url.path.startswith("/repos/"):
            full = url.path.removeprefix("/repos/")
            if full in self.repo_status:
                return httpx.Response(self.repo_status[full])
            if self.readable.get((account, full)):
                return httpx.Response(200, json={"full_name": full, "permissions": {"pull": True}})
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(404)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def app(server_config, gh):
    application = create_app(
        server_config, background=False, http_transport=httpx.MockTransport(gh)
    )
    with TestClient(application, base_url=BASE) as client:
        application.state.client = client
        yield application


@pytest.fixture
def rt(app):
    return app.state.runtime


@pytest.fixture
def client(app) -> TestClient:
    return app.state.client


def configure(rt, *, allowed_orgs=(), webhook=True) -> None:
    with rt.session() as s:
        s.add(Setting(key=github.SETTINGS_KEY, updated_by="t",
                      value={"client_id": "Iv1.test", "allowed_orgs": list(allowed_orgs)}))
        s.add(Setting(key="server", updated_by="t", value={"public_url": BASE}))
        rt.secrets.put(s, github.CLIENT_SECRET, "fake-client-secret-for-tests-0123456789",
                       actor="t")
        if webhook:
            rt.secrets.put(s, github.WEBHOOK_SECRET, WEBHOOK_SECRET, actor="t")


def world(rt) -> None:
    """alice (pre-provisioned) is a developer in Space `team` with two GitHub repos and one
    repository hosted elsewhere."""
    with rt.session() as s:
        alice = policy.create_user(s, "alice", actor="t")
        space = policy.create_space(s, "team", "Team", actor="t")
        for repo_id, url in (
            ("acme-api", "https://github.com/Acme/api.git"),
            ("acme-secret", "git@github.com:acme/secret.git"),
            ("elsewhere", "https://gitlab.example.com/acme/tool.git"),
        ):
            s.add(ManagedRepo(repo_id=repo_id, url=url, branch="main", checkout="x", added_by="t"))
            policy.add_repo_to_space(s, space, repo_id, actor="t")
        policy.grant(s, space, alice, policy.Role.DEVELOPER, actor="t")


def sign_in(client: TestClient, gh: FakeGitHub, account: tuple[str, str]) -> httpx.Response:
    start = client.get("/auth/github/login", follow_redirects=False)
    assert start.status_code == 302, start.text
    query = parse_qs(urlsplit(start.headers["location"]).query)
    code = gh.code_for(account[0], query["code_challenge"][0])
    return client.get(
        "/auth/github/callback", params={"code": code, "state": query["state"][0]},
        follow_redirects=False,
    )


def csrf(client: TestClient) -> dict[str, str]:
    return {CSRF_HEADER: client.get("/api/session").json()["csrf_token"]}


def run_jobs(rt, kind: str) -> list[Job]:
    worker, done = Worker(rt), []
    while (job := worker.run_once()) is not None:
        assert job.kind == kind, (job.kind, job.payload)
        done.append(job)
    return done


def access(rt, user_login="alice") -> dict[str, bool]:
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == user_login)).one()
        return {r.repo_id: r.can_read for r in s.scalars(select(ScmAccess).where(
            ScmAccess.user_id == uid))}


# ---------------------------------------------------------------------- pure functions


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/Acme/API.git", ("github.com", "acme", "api")),
        ("https://github.com/acme/api", ("github.com", "acme", "api")),
        ("git@github.com:acme/api.git", ("github.com", "acme", "api")),
        ("ssh://git@ghe.corp:2222/acme/api.git", ("ghe.corp", "acme", "api")),
        ("https://github.com/acme", None),
        ("/srv/repos/api", None),
    ],
)
def test_parse_repo_url(url, expected):
    ref = parse_repo_url(url)
    assert (None if ref is None else (ref.host, ref.owner, ref.name)) == expected


def test_signature_is_hmac_sha256_of_the_raw_body():
    body = b'{"zen": "x"}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret", body, good)
    assert not verify_signature("s3cret", body + b" ", good)
    assert not verify_signature("other", body, good)
    assert not verify_signature("s3cret", body, None)
    assert not verify_signature("", body, "sha256=")


def test_events_are_interpreted_conservatively():
    host = "github.com"
    repo = {"full_name": "Acme/API"}
    push = interpret_event("push", {"ref": "refs/heads/main", "repository": repo}, host)
    assert push.pushes == [(RepoRef(host, "acme", "api"), "main")]
    assert interpret_event("push", {"ref": "refs/heads/x", "deleted": True,
                                    "repository": repo}, host).empty
    assert interpret_event("push", {"ref": "refs/tags/v1", "repository": repo}, host).empty
    renamed = interpret_event("repository", {
        "action": "renamed", "repository": repo,
        "changes": {"repository": {"name": {"from": "old-api"}}}}, host)
    assert {r.name for r in renamed.repos} == {"api", "old-api"}
    left = interpret_event("organization", {
        "action": "member_removed", "membership": {"user": {"id": 101}},
        "organization": {"login": "Acme"}}, host)
    assert left.users == [("101", "acme")]
    assert interpret_event("star", {"repository": repo}, host).empty


def test_token_bundle_never_shows_a_token():
    bundle = TokenBundle(access_token="fake-gh-access-x", refresh_token="fake-gh-refresh-x")
    assert "fake-gh" not in repr(bundle)
    assert TokenBundle.loads(bundle.dumps()) == bundle


def test_settings_validation():
    ghes = github.GitHubSettings.from_dict({"client_id": "x", "web_url": "https://ghe.corp/"})
    assert ghes.api_url == "https://ghe.corp/api/v3" and ghes.host == "ghe.corp"
    with pytest.raises(ValueError, match="https"):
        github.GitHubSettings.from_dict({"client_id": "x", "web_url": "http://ghe.corp"})
    with pytest.raises(ValueError, match="unknown"):
        github.GitHubSettings.from_dict({"client_id": "x", "client_secret": "no"})


# ---------------------------------------------------------------------------- sign-in


def test_sign_in_is_off_until_configured(client):
    assert client.get("/auth/github/login", follow_redirects=False).status_code == 404
    assert client.get("/api/health").json()["signin"] == []


def test_login_redirect_carries_state_and_pkce(rt, client):
    configure(rt)
    response = client.get("/auth/github/login", follow_redirects=False)
    target = urlsplit(response.headers["location"])
    query = parse_qs(target.query)
    assert (target.scheme, target.netloc, target.path) == (
        "https", "github.com", "/login/oauth/authorize")
    assert query["client_id"] == ["Iv1.test"]
    assert query["redirect_uri"] == [f"{BASE}/auth/github/callback"]
    assert query["code_challenge_method"] == ["S256"]
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{STATE_COOKIE}={query['state'][0]}")
    for flag in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"):
        assert flag.lower() in cookie.lower()


def test_pre_provisioned_user_signs_in_and_gets_a_session(rt, client, gh):
    configure(rt)
    world(rt)
    response = sign_in(client, gh, ALICE)
    assert response.status_code == 303 and response.headers["location"] == "/api/session"
    assert SESSION_COOKIE in response.headers["set-cookie"]
    me = client.get("/api/session").json()
    assert me["login"] == "alice" and me["spaces"][0]["role"] == "developer"
    assert me["identities"][0]["login"] == "alice"
    with rt.session() as s:
        event = s.scalars(select(AuditEvent).where(AuditEvent.action == "signin")).one()
        assert event.detail["method"] == "login-match"
        assert s.scalars(select(Job.kind)).all() == ["scm_check"]
        # The GitHub token is held only as ciphertext.
        for row in s.scalars(select(Secret)):
            assert b"fake-gh-access" not in row.ciphertext + row.wrapped_key
    assert "fake-gh-access" not in json.dumps(me)


def test_state_must_come_from_this_browser_and_is_single_use(rt, client, gh):
    configure(rt)
    world(rt)
    start = client.get("/auth/github/login", follow_redirects=False)
    query = parse_qs(urlsplit(start.headers["location"]).query)
    state = query["state"][0]
    code = gh.code_for(ALICE[0], query["code_challenge"][0])

    stranger = TestClient(client.app, base_url=BASE)  # a different browser: no state cookie
    refused = stranger.get("/auth/github/callback", params={"code": code, "state": state},
                           follow_redirects=False)
    assert refused.status_code == 403 and "this browser" in refused.json()["detail"]

    ok = client.get("/auth/github/callback", params={"code": code, "state": state},
                    follow_redirects=False)
    assert ok.status_code == 303
    client.cookies.set(STATE_COOKIE, state)
    again = client.get("/auth/github/callback", params={"code": code, "state": state},
                       follow_redirects=False)
    assert again.status_code == 403 and "already used" in again.json()["detail"]


def test_unknown_account_is_refused_and_nothing_is_created(rt, client, gh):
    configure(rt)
    world(rt)
    response = sign_in(client, gh, MALLORY)
    assert response.status_code == 403 and "no Gitlas account" in response.json()["detail"]
    with rt.session() as s:
        assert s.scalars(select(User.login).where(User.login == "mallory")).first() is None
        assert s.scalars(select(ScmIdentity)).first() is None


def test_allowed_orgs_provision_members_and_refuse_others(rt, client, gh):
    configure(rt, allowed_orgs=["acme"])
    gh.orgs[(MALLORY[0], "acme")] = "active"
    assert sign_in(client, gh, MALLORY).status_code == 303
    with rt.session() as s:
        mallory = s.scalars(select(User).where(User.login == "mallory")).one()
        assert not mallory.is_admin
        # Provisioned with no Space roles: an admin still decides what they see.
        assert client.get("/api/session").json()["spaces"] == []

    outsider = TestClient(client.app, base_url=BASE)
    with rt.session() as s:
        policy.create_user(s, "alice", actor="t")  # pre-provisioned, but not in the org
    refused = sign_in(outsider, gh, ALICE)
    assert refused.status_code == 403 and "organisation" in refused.json()["detail"]

    gh.org_status = 502  # GitHub cannot answer: fail closed, and say so
    assert sign_in(outsider, gh, ALICE).status_code == 502


def test_identity_is_bound_to_the_account_id_not_the_login(rt, client, gh):
    configure(rt)
    world(rt)
    assert sign_in(client, gh, ALICE).status_code == 303
    # alice renames her GitHub account: still alice in Gitlas.
    gh.accounts[ALICE[0]]["login"] = "alice-renamed"
    assert sign_in(client, gh, ALICE).status_code == 303
    assert client.get("/api/session").json()["login"] == "alice"
    # Someone else registers the freed login "alice": refused, not linked.
    gh.accounts["999"] = {"id": 999, "login": "alice", "name": None}
    intruder = TestClient(client.app, base_url=BASE)
    refused = sign_in(intruder, gh, ("999", "alice"))
    assert refused.status_code == 403 and "different account" in refused.json()["detail"]


def test_disabled_user_cannot_sign_in(rt, client, gh):
    configure(rt)
    world(rt)
    with rt.session() as s:
        s.scalars(select(User).where(User.login == "alice")).one().disabled = True
    assert sign_in(client, gh, ALICE).status_code == 403


# ---------------------------------------------------------------------- read checks


def test_read_check_fills_the_ceiling_from_githubs_answers(rt, client, gh):
    configure(rt)
    world(rt)
    gh.readable[(ALICE[0], "acme/api")] = True
    sign_in(client, gh, ALICE)
    [job] = run_jobs(rt, "scm_check")
    assert job.status == "done", job.error
    assert job.result["readable"] == 1 and job.result["not_readable"] == 1
    # The repository on another host gets no answer at all, so no source.
    assert access(rt) == {"acme-api": True, "acme-secret": False}
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == "alice")).one()
        assert policy.readable_on_scm(
            s, uid, frozenset({"acme-api", "acme-secret", "elsewhere"})) == {"acme-api"}
    assert client.get("/api/session").json()["spaces"][0]["source_readable"] == ["acme-api"]


def test_an_outage_never_grants_and_never_overwrites(rt, client, gh):
    configure(rt)
    world(rt)
    gh.readable[(ALICE[0], "acme/api")] = True
    sign_in(client, gh, ALICE)
    run_jobs(rt, "scm_check")
    with rt.session() as s:
        before = {r.repo_id: r.checked_at for r in s.scalars(select(ScmAccess))}
    gh.repo_status["acme/api"] = 503
    gh.repo_status["acme/secret"] = 503
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == "alice")).one()
    result = scmaccess.refresh_user(rt, uid)
    assert result["unknown"] == 2
    with rt.session() as s:
        # Nothing rewritten: the old answers simply age out of the TTL.
        assert {r.repo_id: r.checked_at for r in s.scalars(select(ScmAccess))} == before


def test_rejected_token_marks_reauth_and_closes_the_ceiling(rt, client, gh):
    configure(rt)
    world(rt)
    gh.readable[(ALICE[0], "acme/api")] = True
    sign_in(client, gh, ALICE)
    run_jobs(rt, "scm_check")
    gh.tokens.clear()  # the user revoked Gitlas on GitHub
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == "alice")).one()
    assert scmaccess.refresh_user(rt, uid)["token_rejected"] is True
    assert access(rt) == {"acme-api": False, "acme-secret": False}
    with rt.session() as s:
        assert s.scalars(select(ScmIdentity.status)).one() == "reauth"


def test_expiring_tokens_are_renewed_before_use(rt, client, gh):
    configure(rt)
    world(rt)
    gh.expires_in = 60  # inside the renewal margin: renew before the first check
    gh.readable[(ALICE[0], "acme/api")] = True
    sign_in(client, gh, ALICE)
    first = set(gh.tokens)
    [job] = run_jobs(rt, "scm_check")
    assert job.status == "done", job.error
    assert len(gh.tokens) == len(first) + 1  # a renewed token was issued and used
    assert access(rt)["acme-api"] is True


def test_leaving_the_allowed_org_disables_the_user(rt, client, gh):
    configure(rt, allowed_orgs=["acme"])
    world(rt)
    gh.orgs[(ALICE[0], "acme")] = "active"
    sign_in(client, gh, ALICE)
    run_jobs(rt, "scm_check")
    del gh.orgs[(ALICE[0], "acme")]
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == "alice")).one()
    assert scmaccess.refresh_user(rt, uid)["disabled"] is True
    assert client.get("/api/session").status_code == 401
    assert access(rt) == {}


def test_only_active_users_are_rechecked(rt, client, gh):
    configure(rt)
    world(rt)
    sign_in(client, gh, ALICE)
    run_jobs(rt, "scm_check")
    with rt.session() as s:
        assert scmaccess.due_users(s) == []  # just checked
        identity = s.scalars(select(ScmIdentity)).one()
        identity.last_checked_at = now() - timedelta(hours=1)
        assert scmaccess.due_users(s) == [identity.user_id]  # stale, live session
        s.execute(WebSession.__table__.delete())
        assert scmaccess.due_users(s) == []  # stale but idle: let it lapse


# ------------------------------------------------------------------------- sessions


def test_session_mints_and_revokes_its_own_tokens_with_csrf(rt, client, gh):
    configure(rt)
    world(rt)
    sign_in(client, gh, ALICE)
    body = {"space": "team", "name": "laptop"}
    assert client.post("/api/session/tokens", json=body).status_code == 403  # no CSRF
    headers = csrf(client)
    evil = client.post("/api/session/tokens", json=body,
                       headers={**headers, "Origin": "https://evil.example"})
    assert evil.status_code == 403
    minted = client.post("/api/session/tokens", json=body, headers=headers)
    assert minted.status_code == 201, minted.text
    token = minted.json()["token"]

    bearer = TestClient(client.app, base_url=BASE)
    me = bearer.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["actor"] == "alice" and me["space"] == "team"
    assert [t["name"] for t in client.get("/api/session/tokens").json()] == ["laptop"]
    assert "token" not in client.get("/api/session/tokens").json()[0]

    nowhere = client.post("/api/session/tokens", json={"space": "nope", "name": "x"},
                          headers=headers)
    assert nowhere.status_code == 404
    revoked = client.delete(f"/api/session/tokens/{minted.json()['id']}", headers=headers)
    assert revoked.json() == {"revoked": True}
    assert bearer.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_a_session_cannot_touch_another_users_token(rt, client, gh):
    configure(rt)
    world(rt)
    with rt.session() as s:
        bob = policy.create_user(s, "bob", actor="t")
        space = s.scalars(select(Space).where(Space.slug == "team")).one()
        policy.grant(s, space, bob, policy.Role.DEVELOPER, actor="t")
        row, _ = policy.create_token(s, user=bob, space=space, name="bob's", actor="t")
        bob_token = row.id
    sign_in(client, gh, ALICE)
    response = client.delete(f"/api/session/tokens/{bob_token}", headers=csrf(client))
    assert response.status_code == 404


def test_sessions_end_on_logout_idle_and_disable(rt, client, gh):
    configure(rt)
    world(rt)
    sign_in(client, gh, ALICE)
    assert client.post("/auth/logout", headers=csrf(client)).json() == {"signed_out": True}
    assert client.get("/api/session").status_code == 401

    sign_in(client, gh, ALICE)
    with rt.session() as s:
        s.scalars(select(WebSession)).one().last_seen_at = now() - timedelta(hours=3)
    assert client.get("/api/session").status_code == 401

    sign_in(client, gh, ALICE)
    with rt.session() as s:
        s.scalars(select(User).where(User.login == "alice")).one().disabled = True
    assert client.get("/api/session").status_code == 401


# ------------------------------------------------------------------------- webhooks


def deliver(client, event: str, payload: dict, *, secret: str = WEBHOOK_SECRET, **headers):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/hooks/github", content=body, headers={
        "X-GitHub-Event": event, "X-Hub-Signature-256": signature,
        "Content-Type": "application/json", **headers})


def test_webhooks_refuse_unsigned_and_misconfigured_deliveries(rt, client):
    assert deliver(client, "ping", {}).status_code == 503  # no secret: accept nothing
    configure(rt)
    assert deliver(client, "ping", {}, secret="wrong-secret").status_code == 401
    assert deliver(client, "ping", {}).status_code == 202


def test_push_queues_a_sync_for_the_matching_repo_and_branch(rt, client):
    configure(rt)
    world(rt)
    response = deliver(client, "push", {"ref": "refs/heads/main",
                                        "repository": {"full_name": "acme/API"}})
    assert response.status_code == 202, response.text
    assert response.json()["queued"] == ["acme-api"]
    other_branch = deliver(client, "push", {"ref": "refs/heads/feature",
                                            "repository": {"full_name": "acme/api"}})
    assert other_branch.json()["queued"] == []
    with rt.session() as s:
        assert [(j.kind, j.payload) for j in s.scalars(select(Job))] == [
            ("sync", {"repo_id": "acme-api"})]
    assert deliver(client, "push", {"ref": "refs/heads/main"}, secret="wrong").status_code == 401


def test_permission_events_forget_answers_and_recheck(rt, client, gh):
    configure(rt)
    world(rt)
    gh.readable[(ALICE[0], "acme/api")] = True
    sign_in(client, gh, ALICE)
    run_jobs(rt, "scm_check")
    assert access(rt)["acme-api"] is True

    response = deliver(client, "repository", {"action": "privatized",
                                              "repository": {"full_name": "acme/api"}})
    assert response.json()["invalidated_repos"] == ["acme-api"]
    assert "acme-api" not in access(rt)  # refused until GitHub answers again
    gh.readable[(ALICE[0], "acme/api")] = False
    run_jobs(rt, "scm_check")
    assert access(rt)["acme-api"] is False


def test_webhook_rejects_form_encoding_and_oversized_bodies(rt, client):
    configure(rt)
    body = b"payload=%7B%7D"
    signature = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    form = client.post("/hooks/github", content=body, headers={
        "X-GitHub-Event": "push", "X-Hub-Signature-256": signature,
        "Content-Type": "application/x-www-form-urlencoded"})
    assert form.status_code == 415
    big = client.post("/hooks/github", content=b" " * (5 * 1024 * 1024 + 1),
                      headers={"Content-Type": "application/json"})
    assert big.status_code == 413


def test_read_answers_from_provider_directly(gh):
    settings = github.GitHubSettings.from_dict({"client_id": "x"})
    provider = github.GitHubProvider(settings, lambda: "unused",
                                     transport=httpx.MockTransport(gh))
    gh.tokens["t"] = ALICE[0]
    gh.readable[(ALICE[0], "acme/api")] = True
    ref = RepoRef("github.com", "acme", "api")
    assert provider.can_read("t", ref) is ReadAnswer.READABLE
    assert provider.can_read("t", RepoRef("github.com", "acme", "x")) is ReadAnswer.NOT_READABLE
    assert provider.can_read("bad", ref) is ReadAnswer.TOKEN_INVALID
    gh.repo_status["acme/api"] = 500
    assert provider.can_read("t", ref) is ReadAnswer.UNKNOWN
