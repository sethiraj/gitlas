"""GitHub and GitHub Enterprise Server: sign-in, read checks and webhooks.

**Use a GitHub App, not an OAuth App.** Both use the same web flow, and this module
works with either, but they differ in what the token Gitlas must hold can do:

* A GitHub App's user token carries only the App's permissions -- for Gitlas,
  *Metadata: read* and *Members: read* -- intersected with what the user can reach. It
  can see that a repository exists and who may read it, and nothing else. It expires
  after eight hours and is renewed with a refresh token.
* An OAuth App needs the ``repo`` scope to see private repositories, and ``repo``
  grants **write** access to every private repository the user can reach. Gitlas would
  then be holding a credential far stronger than anything it needs.

The read check is ``GET /repos/{owner}/{name}`` as the user: the host itself decides,
including SAML SSO enforcement and App installation scope (both answer 403/404, which
read as "not readable").
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

from gitlas_server.scm.base import (
    HttpProvider,
    ProviderSettings,
    ReadAnswer,
    RepoRef,
    ScmError,
    ScmUser,
    TokenBundle,
    WebhookEffect,
    json_body,
    pkce_challenge,
    rate_limited,
)

__all__ = [
    "CLIENT_SECRET",
    "LABEL",
    "PROVIDER",
    "SETTINGS_KEY",
    "WEBHOOK_SECRET",
    "GitHubProvider",
    "GitHubSettings",
    "interpret_event",
    "pkce_challenge",
    "verify_signature",
    "verify_webhook",
    "webhook_event",
]

PROVIDER = "github"
LABEL = "GitHub"
SETTINGS_KEY = "scm.github"
CLIENT_SECRET = "scm/github/client-secret"
WEBHOOK_SECRET = "scm/github/webhook-secret"
_API_VERSION = "2022-11-28"


class GitHubSettings(ProviderSettings):
    """``web_url`` is github.com or a GitHub Enterprise Server origin. ``scopes`` are for
    OAuth Apps only; a GitHub App ignores them."""

    DEFAULT_WEB = "https://github.com"

    @classmethod
    def default_api(cls, web: str) -> str:
        return "https://api.github.com" if web == cls.DEFAULT_WEB else f"{web}/api/v3"


Settings = GitHubSettings


class GitHubProvider(HttpProvider):
    name = PROVIDER
    label = LABEL

    # ------------------------------------------------------------------- sign-in

    def authorize_url(self, *, state: str, verifier: str, redirect_uri: str) -> str:
        query = {
            "client_id": self.settings.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "allow_signup": "false",
        }
        if self.settings.scopes:
            query["scope"] = " ".join(self.settings.scopes)
        return f"{self.settings.web_url}/login/oauth/authorize?{urlencode(query)}"

    def exchange_code(self, code: str, *, verifier: str, redirect_uri: str) -> TokenBundle:
        return self._token_request(
            f"{self.settings.web_url}/login/oauth/access_token",
            {"code": code, "redirect_uri": redirect_uri, "code_verifier": verifier},
        )

    def refresh(self, bundle: TokenBundle) -> TokenBundle:
        if not bundle.can_refresh:
            raise ScmError("the GitHub token cannot be renewed; sign in again")
        return self._token_request(
            f"{self.settings.web_url}/login/oauth/access_token",
            {"grant_type": "refresh_token", "refresh_token": bundle.refresh_token},
        )

    def current_user(self, access_token: str) -> ScmUser:
        response = self._api("GET", "/user", access_token)
        if response is None or response.status_code != 200:
            raise ScmError("GitHub did not return the signed-in account")
        body = json_body(response) or {}
        if "id" not in body or "login" not in body:
            raise ScmError("GitHub did not return the signed-in account")
        return ScmUser(host_user_id=str(body["id"]), login=str(body["login"]),
                       name=body.get("name"))

    def org_member(self, access_token: str, org: str) -> bool | None:
        """True / False from GitHub; None when it gave no usable answer."""
        response = self._api("GET", f"/user/memberships/orgs/{org}", access_token)
        if response is None:
            return None
        if response.status_code == 200:
            return (json_body(response) or {}).get("state") == "active"
        if response.status_code in (403, 404):
            return None if rate_limited(response) else False
        return None

    # --------------------------------------------------------------- read checks

    def can_read(self, access_token: str, repo: RepoRef) -> ReadAnswer:
        response = self._api("GET", f"/repos/{repo.owner}/{repo.name}", access_token)
        if response is None:
            return ReadAnswer.UNKNOWN
        if response.status_code == 200:
            permissions = (json_body(response) or {}).get("permissions")
            if isinstance(permissions, dict) and "pull" in permissions:
                return ReadAnswer.READABLE if permissions["pull"] else ReadAnswer.NOT_READABLE
            return ReadAnswer.READABLE
        if response.status_code == 401:
            return ReadAnswer.TOKEN_INVALID
        if response.status_code in (403, 404):
            return ReadAnswer.UNKNOWN if rate_limited(response) else ReadAnswer.NOT_READABLE
        return ReadAnswer.UNKNOWN

    def _api(self, method: str, path: str, access_token: str):
        return self._get(
            f"{self.settings.api_url}{path}",
            access_token,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": _API_VERSION,
            },
        )


# -------------------------------------------------------------------------- webhooks


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """``X-Hub-Signature-256``: HMAC-SHA256 of the raw body, compared in constant time."""
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):])


def verify_webhook(secret: str, body: bytes, headers: Mapping[str, str]) -> bool:
    return verify_signature(secret, body, headers.get("x-hub-signature-256"))


def webhook_event(headers: Mapping[str, str], payload: dict[str, Any]) -> str:
    return headers.get("x-github-event", "")


#: Events after which some user's read access may have changed.
_REPO_ACCESS_ACTIONS = {
    "privatized", "publicized", "deleted", "renamed", "transferred", "archived", "unarchived",
}


def interpret_event(event: str, payload: dict[str, Any], host: str) -> WebhookEffect:
    """Turn a verified delivery into actions. Unknown events do nothing."""
    effect = WebhookEffect()
    repo = _repo(payload.get("repository"), host)
    action = payload.get("action")

    if event == "push":
        ref = str(payload.get("ref") or "")
        if repo and ref.startswith("refs/heads/") and not payload.get("deleted"):
            effect.pushes.append((repo, ref[len("refs/heads/"):]))
    elif event == "repository" and repo and action in _REPO_ACCESS_ACTIONS:
        effect.repos.append(repo)
        old = (payload.get("changes") or {}).get("repository", {}).get("name", {}).get("from")
        if old:
            effect.repos.append(RepoRef(host, repo.owner, str(old).lower()))
    elif event in ("member", "team_add") and repo:
        effect.repos.append(repo)
    elif event == "team":
        if repo:
            effect.repos.append(repo)
        elif (org := _login(payload.get("organization"))):
            effect.owners.append(org)
    elif event == "membership":
        member, org = payload.get("member") or {}, _login(payload.get("organization"))
        if member.get("id") is not None:
            effect.users.append((str(member["id"]), org))
    elif event == "organization" and action in ("member_removed", "member_added"):
        user = (payload.get("membership") or {}).get("user") or {}
        if user.get("id") is not None:
            effect.users.append((str(user["id"]), _login(payload.get("organization"))))
    elif event == "installation_repositories":
        for item in payload.get("repositories_removed") or []:
            if (removed := _repo(item, host)):
                effect.repos.append(removed)
    elif event == "installation" and action in ("deleted", "suspend"):
        account = _login((payload.get("installation") or {}).get("account"))
        if account:
            effect.owners.append(account)
    elif event == "github_app_authorization" and action == "revoked":
        sender = payload.get("sender") or {}
        if sender.get("id") is not None:
            effect.users.append((str(sender["id"]), None))
    return effect


def _login(account: Any) -> str | None:
    login = account.get("login") if isinstance(account, dict) else None
    return str(login).lower() if login else None


def _repo(data: Any, host: str) -> RepoRef | None:
    if not isinstance(data, dict):
        return None
    full = str(data.get("full_name") or "")
    owner, _, name = full.partition("/")
    if not owner or not name:
        return None
    return RepoRef(host, owner.lower(), name.lower())
