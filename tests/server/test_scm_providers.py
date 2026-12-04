"""G2-C acceptance: GitLab, Bitbucket Cloud and Azure DevOps, and several hosts at once.

``FakeHosts`` stands in for all four SCM hosts behind one httpx transport. Each fake
implements only the endpoints Gitlas calls, with the checks the real host makes (PKCE,
client authentication, bearer tokens). They are built from the hosts' documented
behaviour; they are not recordings of live traffic.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from gitlas_server import policy, scm, scmaccess
from gitlas_server.api import create_app
from gitlas_server.controlplane.models import (
    AuditEvent,
    Job,
    ManagedRepo,
    ScmAccess,
    ScmIdentity,
    Setting,
    User,
)
from gitlas_server.scm import azure, bitbucket, gitlab
from gitlas_server.scm.base import ReadAnswer, RepoRef, parse_repo_url, pkce_challenge
from gitlas_server.worker import Worker
from tests.server.test_github_signin import FakeGitHub

BASE = "https://testserver"
CLIENT_SECRET = "fake-client-secret-for-tests-0123456789"
HOOK_SECRET = "fake-webhook-secret-for-tests-0123456789"
TENANT = "acme.onmicrosoft.com"
GITLAB_WEB = "https://gitlab.example.com"


class FakeHosts:
    """GitLab (self-managed), Bitbucket Cloud and Azure DevOps (+ GitHub via FakeGitHub)."""

    def __init__(self) -> None:
        self.github = FakeGitHub()
        self.accounts = {
            "gitlab": {"7": {"id": 7, "username": "alice", "name": "Alice"},
                       "8": {"id": 8, "username": "bob", "name": "Bob"}},
            "bitbucket": {"{a-1}": {"account_id": "{a-1}", "username": "alice",
                                    "display_name": "Alice"}},
            "azure": {"guid-a": {"id": "guid-a", "emailAddress": "Alice@acme.com",
                                 "displayName": "Alice"}},
        }
        self.codes: dict[str, tuple[str, str, str]] = {}
        self.tokens: dict[str, tuple[str, str]] = {}  # token -> (provider, account)
        self.gitlab_projects: dict[str, dict] = {}  # path -> project
        self.gitlab_members: dict[tuple[str, str], int] = {}  # (path or group, uid) -> level
        self.readable: dict[tuple[str, str, str], bool] = {}  # (provider, account, repo)
        self.workspaces: dict[str, list[str]] = {}
        self.ado_orgs: dict[str, list[str]] = {}
        self.basic_auth_seen = False
        self._n = 0

    def code_for(self, provider: str, account: str, challenge: str) -> str:
        if provider == "github":
            return self.github.code_for(account, challenge)
        self._n += 1
        code = f"{provider}-code-{self._n}"
        self.codes[code] = (provider, account, challenge)
        return code

    def _issue(self, provider: str, account: str) -> httpx.Response:
        self._n += 1
        token = f"fake-{provider}-access-{self._n}"
        self.tokens[token] = (provider, account)
        return httpx.Response(200, json={
            "access_token": token, "token_type": "bearer", "expires_in": 7200,
            "refresh_token": f"fake-{provider}-refresh-{self._n}"})

    def _exchange(self, provider: str, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if provider == "bitbucket":
            scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
            assert scheme == "Basic"
            assert base64.b64decode(encoded).decode() == f"bb-client:{CLIENT_SECRET}"
            self.basic_auth_seen = True
        else:
            assert form["client_secret"] == CLIENT_SECRET
        if provider == "azure":
            assert "vso.code" in form["scope"]
        found = self.codes.pop(form.get("code", ""), None)
        if found is None or found[0] != provider:
            return httpx.Response(400, json={"error": "invalid_grant"})
        _, account, challenge = found
        if pkce_challenge(form["code_verifier"]) != challenge:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return self._issue(provider, account)

    def _who(self, request: httpx.Request, provider: str) -> str | None:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        owner = self.tokens.get(token)
        return owner[1] if owner and owner[0] == provider else None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.raw_path.decode().split("?", 1)[0]
        if host in ("github.com", "api.github.com"):
            return self.github(request)

        if host == "gitlab.example.com":
            if path == "/oauth/token":
                return self._exchange("gitlab", request)
            who = self._who(request, "gitlab")
            if who is None:
                return httpx.Response(401, json={"message": "401 Unauthorized"})
            parts = [unquote(p) for p in path.removeprefix("/api/v4/").split("/")]
            if parts == ["user"]:
                return httpx.Response(200, json=self.accounts["gitlab"][who])
            if parts[0] == "groups" and parts[2:4] == ["members", "all"]:
                level = self.gitlab_members.get((parts[1], parts[4]))
                return httpx.Response(200, json={"access_level": level, "state": "active"}) \
                    if level else httpx.Response(404)
            if parts[0] == "projects" and len(parts) == 2:
                project = self.gitlab_projects.get(parts[1])
                visible = project and (project["visibility"] != "private"
                                       or (parts[1], who) in self.gitlab_members)
                return httpx.Response(200, json=project) if visible else httpx.Response(404)
            if parts[0] == "projects" and parts[2:4] == ["members", "all"]:
                by_id = {str(p["id"]): k for k, p in self.gitlab_projects.items()}
                level = self.gitlab_members.get((by_id.get(parts[1], ""), parts[4]))
                return httpx.Response(200, json={"access_level": level}) \
                    if level else httpx.Response(404)
            return httpx.Response(404)

        if host == "bitbucket.org" and path == "/site/oauth2/access_token":
            return self._exchange("bitbucket", request)
        if host == "api.bitbucket.org":
            who = self._who(request, "bitbucket")
            if who is None:
                return httpx.Response(401)
            if path == "/2.0/user":
                return httpx.Response(200, json=self.accounts["bitbucket"][who])
            if path == "/2.0/user/permissions/workspaces":
                return httpx.Response(200, json={"values": [
                    {"workspace": {"slug": ws}} for ws in self.workspaces.get(who, [])]})
            if path.startswith("/2.0/repositories/"):
                repo = path.removeprefix("/2.0/repositories/")
                ok = self.readable.get(("bitbucket", who, repo))
                return httpx.Response(200, json={"full_name": repo}) if ok else httpx.Response(404)
            return httpx.Response(404)

        if host == "login.microsoftonline.com":
            assert path == f"/{TENANT}/oauth2/v2.0/token"
            return self._exchange("azure", request)
        if host == "app.vssps.visualstudio.com":
            who = self._who(request, "azure")
            if who is None:
                return httpx.Response(203, text="<html>sign in</html>")
            if path == "/_apis/profile/profiles/me":
                return httpx.Response(200, json=self.accounts["azure"][who])
            if path == "/_apis/accounts":
                return httpx.Response(200, json={"value": [
                    {"accountName": o} for o in self.ado_orgs.get(who, [])]})
        if host == "dev.azure.com":
            who = self._who(request, "azure")
            if who is None:
                return httpx.Response(203, text="<html>sign in</html>")
            org, project, _, _, _, repo = [unquote(p) for p in path.strip("/").split("/")]
            if self.readable.get(("azure", who, f"{org}/{project}/{repo}".lower())):
                return httpx.Response(200, json={"name": repo})
            return httpx.Response(401, json={"message": "TF400813: not authorized"})
        return httpx.Response(404)


SETTINGS = {
    "gitlab": {"client_id": "gl-client", "web_url": GITLAB_WEB},
    "bitbucket": {"client_id": "bb-client"},
    "azure": {"client_id": "az-client", "tenant": TENANT},
    "github": {"client_id": "Iv1.test"},
}
ACCOUNTS = {"gitlab": "7", "bitbucket": "{a-1}", "azure": "guid-a", "github": "101"}
LOGINS = {"gitlab": "alice", "bitbucket": "alice", "azure": "alice@acme.com", "github": "alice"}


@pytest.fixture
def hosts() -> FakeHosts:
    return FakeHosts()


@pytest.fixture
def app(server_config, hosts):
    application = create_app(
        server_config, background=False, http_transport=httpx.MockTransport(hosts)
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


def configure(rt, *names: str, allowed: dict[str, list[str]] | None = None) -> None:
    with rt.session() as s:
        if s.get(Setting, "server") is None:
            s.add(Setting(key="server", updated_by="t", value={"public_url": BASE}))
        for name in names:
            module = scm.spec(name)
            value = dict(SETTINGS[name], allowed_orgs=(allowed or {}).get(name, []))
            s.add(Setting(key=module.SETTINGS_KEY, updated_by="t", value=value))
            rt.secrets.put(s, module.CLIENT_SECRET, CLIENT_SECRET, actor="t")
            rt.secrets.put(s, module.WEBHOOK_SECRET, HOOK_SECRET, actor="t")


REPOS = {
    "gl-api": "https://gitlab.example.com/acme/platform/api.git",
    "bb-billing": "https://bitbucket.org/acme/billing.git",
    "ado-ledger": "https://dev.azure.com/acme/Payments/_git/ledger",
    "gh-web": "https://github.com/acme/web.git",
}


def world(rt, login: str = "alice") -> None:
    with rt.session() as s:
        user = policy.create_user(s, login, actor="t")
        space = policy.create_space(s, "team", "Team", actor="t")
        for repo_id, url in REPOS.items():
            s.add(ManagedRepo(repo_id=repo_id, url=url, branch="main", checkout="x", added_by="t"))
            policy.add_repo_to_space(s, space, repo_id, actor="t")
        policy.grant(s, space, user, policy.Role.DEVELOPER, actor="t")


def sign_in(client, hosts, provider: str, account: str, *, connect: bool = False):
    start = client.get(f"/auth/{provider}/login", params={"connect": 1} if connect else None,
                       follow_redirects=False)
    if start.status_code != 302:
        return start
    query = parse_qs(urlsplit(start.headers["location"]).query)
    code = hosts.code_for(provider, account, query["code_challenge"][0])
    return client.get(f"/auth/{provider}/callback",
                      params={"code": code, "state": query["state"][0]},
                      follow_redirects=False)


def access(rt, login="alice") -> dict[str, bool]:
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == login)).one()
        return {r.repo_id: r.can_read
                for r in s.scalars(select(ScmAccess).where(ScmAccess.user_id == uid))}


def run_checks(rt) -> list[Job]:
    worker, done = Worker(rt), []
    while (job := worker.run_once()) is not None:
        assert job.kind == "scm_check" and job.status == "done", (job.kind, job.error)
        done.append(job)
    return done


# ------------------------------------------------------------------- URLs and settings


GL, ADO = "gitlab.example.com", "dev.azure.com"
LEDGER = (ADO, "acme/payments", "ledger")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://{GL}/acme/platform/api.git", (GL, "acme/platform", "api")),
        (f"git@{GL}:acme/platform/api.git", (GL, "acme/platform", "api")),
        ("https://dev.azure.com/acme/Payments/_git/ledger", LEDGER),
        ("https://acme@dev.azure.com/acme/Pay%20Ments/_git/Ledger",
         (ADO, "acme/pay ments", "ledger")),
        ("https://acme.visualstudio.com/DefaultCollection/Payments/_git/ledger", LEDGER),
        ("git@ssh.dev.azure.com:v3/acme/Payments/ledger", LEDGER),
        ("https://dev.azure.com/acme/Payments", None),
        ("https://bitbucket.org/acme/billing.git", ("bitbucket.org", "acme", "billing")),
    ],
)
def test_clone_urls_of_every_host_parse(url, expected):
    ref = parse_repo_url(url)
    assert (None if ref is None else (ref.host, ref.owner, ref.name)) == expected


def test_provider_settings_are_validated():
    assert gitlab.Settings.from_dict({"client_id": "x", "web_url": GITLAB_WEB}).api_url == (
        f"{GITLAB_WEB}/api/v4")
    with pytest.raises(ValueError, match=r"only https://bitbucket\.org"):
        bitbucket.Settings.from_dict({"client_id": "x", "web_url": "https://bb.corp"})
    with pytest.raises(ValueError, match="tenant is required"):
        azure.Settings.from_dict({"client_id": "x"})
    for alias in ("common", "organizations", "consumers"):
        with pytest.raises(ValueError, match="multi-tenant"):
            azure.Settings.from_dict({"client_id": "x", "tenant": alias})
    with pytest.raises(ValueError, match="unknown"):
        gitlab.Settings.from_dict({"client_id": "x", "tenant": TENANT})


# ------------------------------------------------------------------------- sign-in


def test_authorize_urls_ask_only_for_read_access(rt, client):
    configure(rt, "gitlab", "bitbucket", "azure")
    urls = {p: urlsplit(client.get(f"/auth/{p}/login", follow_redirects=False)
                        .headers["location"]) for p in ("gitlab", "bitbucket", "azure")}
    gl = parse_qs(urls["gitlab"].query)
    assert urls["gitlab"].netloc == "gitlab.example.com" and gl["scope"] == ["read_api"]
    assert gl["redirect_uri"] == [f"{BASE}/auth/gitlab/callback"]
    assert "redirect_uri" not in parse_qs(urls["bitbucket"].query)  # fixed on the consumer
    az = parse_qs(urls["azure"].query)
    assert urls["azure"].path == f"/{TENANT}/oauth2/v2.0/authorize"
    assert az["scope"][0].split() == list(azure.DEFAULT_SCOPES)
    assert all(parse_qs(u.query)["code_challenge_method"] == ["S256"] for u in urls.values())


def test_unknown_or_unconfigured_providers_are_404(rt, client):
    assert client.get("/auth/sourceforge/login", follow_redirects=False).status_code == 404
    response = client.get("/auth/gitlab/login", follow_redirects=False)
    assert response.status_code == 404 and "GitLab" in response.json()["detail"]
    assert client.get("/api/health").json()["signin"] == []
    configure(rt, "azure", "gitlab")
    assert client.get("/api/health").json()["signin"] == ["gitlab", "azure"]


@pytest.mark.parametrize("provider", ["gitlab", "bitbucket", "azure"])
def test_each_host_signs_in_a_pre_provisioned_user(rt, client, hosts, provider):
    configure(rt, provider)
    world(rt, LOGINS[provider])
    response = sign_in(client, hosts, provider, ACCOUNTS[provider])
    assert response.status_code == 303, response.text
    me = client.get("/api/session").json()
    assert me["login"] == LOGINS[provider]
    assert [(i["provider"], i["login"]) for i in me["identities"]] == [
        (provider, LOGINS[provider])]
    if provider == "bitbucket":
        assert hosts.basic_auth_seen  # client credentials in the header, not the body
    with rt.session() as s:
        identity = s.scalars(select(ScmIdentity)).one()
        assert identity.host_user_id == ACCOUNTS[provider]


@pytest.mark.parametrize(("provider", "org"), [("gitlab", "acme"), ("bitbucket", "acme"),
                                               ("azure", "acme")])
def test_allowed_orgs_on_every_host(rt, client, hosts, provider, org):
    configure(rt, provider, allowed={provider: [org]})
    refused = sign_in(client, hosts, provider, ACCOUNTS[provider])
    assert refused.status_code == 403 and "organisation" in refused.json()["detail"]
    if provider == "gitlab":
        hosts.gitlab_members[(org, "7")] = 30
    elif provider == "bitbucket":
        hosts.workspaces["{a-1}"] = [org]
    else:
        hosts.ado_orgs["guid-a"] = [org]
    assert sign_in(client, hosts, provider, ACCOUNTS[provider]).status_code == 303
    with rt.session() as s:
        event = s.scalars(select(AuditEvent).where(AuditEvent.action == "signin")).one()
        assert event.detail["method"] == "org-provision"


# ------------------------------------------------------------- one person, two hosts


def test_the_same_login_on_another_host_is_not_the_same_person(rt, client, hosts):
    configure(rt, "github", "gitlab")
    world(rt)
    assert sign_in(client, hosts, "github", "101").status_code == 303
    # A *different* person who happens to be "alice" on GitLab.
    stranger = TestClient(client.app, base_url=BASE)
    refused = sign_in(stranger, hosts, "gitlab", "7")
    assert refused.status_code == 403 and "different account" in refused.json()["detail"]
    with rt.session() as s:
        assert s.scalars(select(ScmIdentity.provider)).all() == ["github"]


def test_a_signed_in_user_connects_a_second_host(rt, client, hosts):
    configure(rt, "github", "gitlab")
    world(rt)
    assert sign_in(client, hosts, "github", "101").status_code == 303
    connected = sign_in(client, hosts, "gitlab", "7", connect=True)
    assert connected.status_code == 303, connected.text
    me = client.get("/api/session").json()
    assert sorted(i["provider"] for i in me["identities"]) == ["github", "gitlab"]
    with rt.session() as s:
        methods = [e.detail["method"] for e in s.scalars(
            select(AuditEvent).where(AuditEvent.action == "signin").order_by(AuditEvent.id))]
        assert methods == ["login-match", "connect"]


def test_connect_needs_a_session_and_an_unclaimed_account(rt, client, hosts):
    configure(rt, "github", "gitlab")
    world(rt)
    assert client.get("/auth/gitlab/login", params={"connect": 1},
                      follow_redirects=False).status_code == 401
    with rt.session() as s:
        policy.create_user(s, "bob", actor="t")
    bob = TestClient(client.app, base_url=BASE)
    hosts.github.accounts["202"] = {"id": 202, "login": "bob", "name": None}
    assert sign_in(bob, hosts, "github", "202").status_code == 303
    assert sign_in(bob, hosts, "gitlab", "7", connect=True).status_code == 303  # bob takes 7
    assert sign_in(client, hosts, "github", "101").status_code == 303
    refused = sign_in(client, hosts, "gitlab", "7", connect=True)
    assert refused.status_code == 403 and "another user" in refused.json()["detail"]


# --------------------------------------------------------------------- read checks


def gitlab_provider(hosts) -> gitlab.GitLabProvider:
    settings = gitlab.Settings.from_dict(SETTINGS["gitlab"])
    provider = gitlab.GitLabProvider(settings, lambda: CLIENT_SECRET,
                                     transport=httpx.MockTransport(hosts))
    hosts.tokens["glt"] = ("gitlab", "7")
    return provider


def test_gitlab_reads_code_access_not_just_visibility(hosts):
    provider = gitlab_provider(hosts)
    add = hosts.gitlab_projects.__setitem__
    add("acme/open", {"id": 1, "visibility": "internal", "repository_access_level": "enabled"})
    add("acme/members-code", {"id": 2, "visibility": "internal",
                              "repository_access_level": "private"})
    add("acme/platform/api", {"id": 3, "visibility": "private",
                              "repository_access_level": "enabled"})
    add("acme/nocode", {"id": 4, "visibility": "public", "repository_access_level": "disabled"})

    def answer(path):
        owner, _, name = path.rpartition("/")
        return provider.can_read("glt", RepoRef("gitlab.example.com", owner, name))

    assert answer("acme/open") is ReadAnswer.READABLE
    assert answer("acme/members-code") is ReadAnswer.NOT_READABLE  # visible, code is not
    hosts.gitlab_members[("acme/members-code", "7")] = 20
    assert answer("acme/members-code") is ReadAnswer.READABLE  # Reporter reads code
    hosts.gitlab_members[("acme/platform/api", "7")] = 10
    assert answer("acme/platform/api") is ReadAnswer.NOT_READABLE  # Guest cannot
    hosts.gitlab_members[("acme/platform/api", "7")] = 30
    assert answer("acme/platform/api") is ReadAnswer.READABLE
    assert answer("acme/nocode") is ReadAnswer.NOT_READABLE
    assert answer("acme/missing") is ReadAnswer.NOT_READABLE
    assert provider.can_read("bad", RepoRef("gitlab.example.com", "acme", "open")) is (
        ReadAnswer.TOKEN_INVALID)


def test_azure_tells_a_refused_project_from_a_dead_token(hosts):
    settings = azure.Settings.from_dict(SETTINGS["azure"])
    provider = azure.AzureDevOpsProvider(settings, lambda: CLIENT_SECRET,
                                         transport=httpx.MockTransport(hosts))
    hosts.tokens["azt"] = ("azure", "guid-a")
    hosts.readable[("azure", "guid-a", "acme/payments/ledger")] = True
    ledger = RepoRef("dev.azure.com", "acme/payments", "ledger")
    assert provider.can_read("azt", ledger) is ReadAnswer.READABLE
    # Azure DevOps answers 401 for "not your project": the token still works.
    assert provider.can_read("azt", RepoRef("dev.azure.com", "acme/hr", "x")) is (
        ReadAnswer.NOT_READABLE)
    assert provider.can_read("dead", ledger) is ReadAnswer.TOKEN_INVALID


def test_one_user_is_checked_on_every_host_they_use(rt, client, hosts):
    configure(rt, "github", "gitlab", "bitbucket", "azure")
    world(rt)
    hosts.github.readable[("101", "acme/web")] = True
    hosts.gitlab_projects["acme/platform/api"] = {
        "id": 3, "visibility": "private", "repository_access_level": "enabled"}
    hosts.gitlab_members[("acme/platform/api", "7")] = 30
    assert sign_in(client, hosts, "github", "101").status_code == 303
    assert sign_in(client, hosts, "gitlab", "7", connect=True).status_code == 303
    run_checks(rt)
    # Bitbucket and Azure DevOps repos get no answer: alice has no account there.
    assert access(rt) == {"gh-web": True, "gl-api": True}
    with rt.session() as s:
        uid = s.scalars(select(User.id).where(User.login == "alice")).one()
        assert policy.readable_on_scm(s, uid, frozenset(REPOS)) == {"gh-web", "gl-api"}

    result = scmaccess.refresh_user(rt, uid)
    assert result["github"]["readable"] == 1 and result["gitlab"]["readable"] == 1
    assert "bitbucket" not in result and "azure" not in result


# ------------------------------------------------------------------------ webhooks


def hook(client, provider: str, payload: dict, headers: dict[str, str]):
    return client.post(f"/hooks/{provider}", content=json.dumps(payload).encode(),
                       headers={"Content-Type": "application/json", **headers})


def bb_signature(payload: dict, secret: str = HOOK_SECRET) -> str:
    body = json.dumps(payload).encode()
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def basic(password: str) -> str:
    return "Basic " + base64.b64encode(f"gitlas:{password}".encode()).decode()


def test_each_host_authenticates_its_webhooks(rt, client):
    configure(rt, "gitlab", "bitbucket", "azure")
    assert hook(client, "gitlab", {}, {"X-Gitlab-Token": "wrong"}).status_code == 401
    assert hook(client, "gitlab", {}, {}).status_code == 401
    assert hook(client, "gitlab", {}, {"X-Gitlab-Token": HOOK_SECRET}).status_code == 202
    assert hook(client, "bitbucket", {}, {"X-Hub-Signature": bb_signature({}, "x")}
                ).status_code == 401
    assert hook(client, "bitbucket", {}, {"X-Hub-Signature": bb_signature({})}
                ).status_code == 202
    assert hook(client, "azure", {}, {"Authorization": basic("wrong")}).status_code == 401
    assert hook(client, "azure", {}, {"Authorization": "Basic !!!"}).status_code == 401
    assert hook(client, "azure", {}, {"Authorization": basic(HOOK_SECRET)}).status_code == 202


def test_pushes_from_every_host_queue_the_right_sync(rt, client):
    configure(rt, "gitlab", "bitbucket", "azure")
    world(rt)
    gl = hook(client, "gitlab", {
        "object_kind": "push", "ref": "refs/heads/main", "after": "a" * 40,
        "project": {"path_with_namespace": "Acme/Platform/API"}},
        {"X-Gitlab-Token": HOOK_SECRET})
    assert gl.json()["queued"] == ["gl-api"]
    payload = {"repository": {"full_name": "acme/billing"},
               "push": {"changes": [{"new": {"type": "branch", "name": "main"}},
                                    {"new": None}]}}
    bb = hook(client, "bitbucket", payload,
              {"X-Event-Key": "repo:push", "X-Hub-Signature": bb_signature(payload)})
    assert bb.json()["queued"] == ["bb-billing"]
    az = hook(client, "azure", {
        "eventType": "git.push",
        "resource": {"repository": {
            "remoteUrl": "https://acme@dev.azure.com/acme/Payments/_git/ledger"},
            "refUpdates": [{"name": "refs/heads/main", "newObjectId": "b" * 40}]}},
        {"Authorization": basic(HOOK_SECRET)})
    assert az.json()["queued"] == ["ado-ledger"]
    deleted = hook(client, "gitlab", {
        "object_kind": "push", "ref": "refs/heads/main", "after": "0" * 40,
        "project": {"path_with_namespace": "acme/platform/api"}},
        {"X-Gitlab-Token": HOOK_SECRET})
    assert deleted.json() == {"event": "push"}  # a deleted branch is not synced


def test_gitlab_group_membership_changes_reach_subgroup_projects(rt, client, hosts):
    configure(rt, "gitlab")
    world(rt)
    hosts.gitlab_projects["acme/platform/api"] = {
        "id": 3, "visibility": "private", "repository_access_level": "enabled"}
    hosts.gitlab_members[("acme/platform/api", "7")] = 30
    assert sign_in(client, hosts, "gitlab", "7").status_code == 303
    run_checks(rt)
    assert access(rt) == {"gl-api": True}
    # alice leaves the top-level group: the subgroup project's answer must go too.
    response = hook(client, "gitlab", {"event_name": "user_remove_from_group",
                                       "user_id": 7, "group_path": "acme"},
                    {"X-Gitlab-Token": HOOK_SECRET})
    assert response.json()["rechecking_users"] and access(rt) == {}
    del hosts.gitlab_members[("acme/platform/api", "7")]
    run_checks(rt)
    assert access(rt) == {"gl-api": False}
