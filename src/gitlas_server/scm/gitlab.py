"""GitLab (gitlab.com and self-managed): sign-in, read checks and webhooks.

Register an **OAuth application** (user, group or instance level) with the scope
``read_api`` only. ``read_api`` is read-only across the API; Gitlas never asks for
``api``, which can write. Access tokens expire after two hours and are renewed with
a refresh token, which GitLab rotates on every use.

**The read check** has to be more careful than on GitHub, because a project being
*visible* does not mean its *code* is: a project can restrict its repository to members
(``repository_access_level: private``) or disable it. So:

1. ``GET /projects/:path`` as the user. 404/403 -> not readable.
2. Repository disabled -> not readable.
3. Repository enabled and the project public or internal -> readable (GitLab has already
   decided the user may see it; external users never see internal projects).
4. Otherwise ask ``GET /projects/:id/members/all/:user`` -- which includes inherited and
   shared-group membership -- and require at least Reporter (20), the lowest role that
   can read code in a private project.

**Webhooks** carry the shared secret in ``X-Gitlab-Token`` (GitLab does not sign the
body). Project hooks deliver pushes; a group or system hook additionally delivers the
membership and project events that change who can read what.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode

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
    "GitLabProvider",
    "GitLabSettings",
    "interpret_event",
    "verify_webhook",
    "webhook_event",
]

PROVIDER = "gitlab"
LABEL = "GitLab"
SETTINGS_KEY = "scm.gitlab"
CLIENT_SECRET = "scm/gitlab/client-secret"
WEBHOOK_SECRET = "scm/gitlab/webhook-secret"
DEFAULT_SCOPES = ("read_api",)
#: Reporter: the lowest role that can read the repository of a private project.
REPORTER = 20
_ZERO_SHA = "0" * 40


class GitLabSettings(ProviderSettings):
    DEFAULT_WEB = "https://gitlab.com"

    @classmethod
    def default_api(cls, web: str) -> str:
        return f"{web}/api/v4"


Settings = GitLabSettings


def _path(value: str) -> str:
    return quote(value, safe="")


class GitLabProvider(HttpProvider):
    name = PROVIDER
    label = LABEL

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._user_ids: dict[str, str | None] = {}

    # ------------------------------------------------------------------- sign-in

    def authorize_url(self, *, state: str, verifier: str, redirect_uri: str) -> str:
        query = {
            "client_id": self.settings.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "state": state,
            "scope": " ".join(self.settings.scopes or DEFAULT_SCOPES),
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{self.settings.web_url}/oauth/authorize?{urlencode(query)}"

    def exchange_code(self, code: str, *, verifier: str, redirect_uri: str) -> TokenBundle:
        return self._token_request(
            f"{self.settings.web_url}/oauth/token",
            {"grant_type": "authorization_code", "code": code,
             "redirect_uri": redirect_uri, "code_verifier": verifier},
        )

    def refresh(self, bundle: TokenBundle) -> TokenBundle:
        if not bundle.can_refresh:
            raise ScmError("the GitLab token cannot be renewed; sign in again")
        return self._token_request(
            f"{self.settings.web_url}/oauth/token",
            {"grant_type": "refresh_token", "refresh_token": bundle.refresh_token},
        )

    def current_user(self, access_token: str) -> ScmUser:
        response = self._get(f"{self.settings.api_url}/user", access_token)
        body = json_body(response) if response is not None and response.status_code == 200 else None
        if not body or "id" not in body or "username" not in body:
            raise ScmError("GitLab did not return the signed-in account")
        self._user_ids[access_token] = str(body["id"])
        return ScmUser(str(body["id"]), str(body["username"]), body.get("name"))

    def _user_id(self, access_token: str) -> str | None:
        if access_token not in self._user_ids:
            try:
                self.current_user(access_token)
            except ScmError:
                self._user_ids[access_token] = None
        return self._user_ids.get(access_token)

    def org_member(self, access_token: str, group: str) -> bool | None:
        """Membership of `group` (direct or inherited). None when GitLab gave no answer."""
        user_id = self._user_id(access_token)
        if user_id is None:
            return None
        response = self._get(
            f"{self.settings.api_url}/groups/{_path(group)}/members/all/{user_id}", access_token
        )
        if response is None or rate_limited(response):
            return None
        if response.status_code == 200:
            return (json_body(response) or {}).get("state", "active") == "active"
        if response.status_code in (403, 404):
            return False
        return None

    # --------------------------------------------------------------- read checks

    def can_read(self, access_token: str, repo: RepoRef) -> ReadAnswer:
        response = self._get(
            f"{self.settings.api_url}/projects/{_path(repo.full_name)}", access_token
        )
        answer = _classify(response)
        if answer is not None:
            return answer
        project = json_body(response) or {}
        level = project.get("repository_access_level")
        if level == "disabled":
            return ReadAnswer.NOT_READABLE
        if level == "enabled" and project.get("visibility") in ("public", "internal"):
            return ReadAnswer.READABLE

        user_id = self._user_id(access_token)
        if user_id is None or "id" not in project:
            return ReadAnswer.UNKNOWN
        member = self._get(
            f"{self.settings.api_url}/projects/{project['id']}/members/all/{user_id}",
            access_token,
        )
        answer = _classify(member)
        if answer is not None:
            return answer
        access = (json_body(member) or {}).get("access_level")
        if not isinstance(access, int):
            return ReadAnswer.UNKNOWN
        return ReadAnswer.READABLE if access >= REPORTER else ReadAnswer.NOT_READABLE


def _classify(response) -> ReadAnswer | None:
    """The answer implied by a non-200 response, or None to read the body."""
    if response is None:
        return ReadAnswer.UNKNOWN
    if response.status_code == 200:
        return None
    if response.status_code == 401:
        return ReadAnswer.TOKEN_INVALID
    if rate_limited(response):
        return ReadAnswer.UNKNOWN
    if response.status_code in (403, 404):
        return ReadAnswer.NOT_READABLE
    return ReadAnswer.UNKNOWN


# -------------------------------------------------------------------------- webhooks


def verify_webhook(secret: str, body: bytes, headers: Mapping[str, str]) -> bool:
    presented = headers.get("x-gitlab-token")
    if not secret or not presented:
        return False
    return hmac.compare_digest(secret.encode("utf-8"), presented.encode("utf-8"))


def webhook_event(headers: Mapping[str, str], payload: dict[str, Any]) -> str:
    return str(payload.get("event_name") or payload.get("object_kind") or "")


_TEAM_EVENTS = {"user_add_to_team", "user_remove_from_team", "user_update_for_team"}
_GROUP_MEMBER_EVENTS = {"user_add_to_group", "user_remove_from_group", "user_update_for_group"}
_PROJECT_EVENTS = {"project_destroy", "project_rename", "project_transfer", "project_update"}


def _ref(host: str, path: Any) -> RepoRef | None:
    if not isinstance(path, str) or "/" not in path:
        return None
    owner, _, name = path.lower().rpartition("/")
    return RepoRef(host, owner, name) if owner and name else None


def interpret_event(event: str, payload: dict[str, Any], host: str) -> WebhookEffect:
    """Project, group and system hook payloads. Unknown events do nothing."""
    effect = WebhookEffect()
    if event in ("push", "repository_update"):
        ref = str(payload.get("ref") or "")
        project = payload.get("project") or {}
        repo = _ref(host, project.get("path_with_namespace"))
        if repo and ref.startswith("refs/heads/") and payload.get("after") != _ZERO_SHA:
            effect.pushes.append((repo, ref[len("refs/heads/"):]))
    elif event in _TEAM_EVENTS:
        if (repo := _ref(host, payload.get("project_path_with_namespace"))):
            effect.repos.append(repo)
    elif event in _GROUP_MEMBER_EVENTS:
        if payload.get("user_id") is not None:
            group = payload.get("group_path")
            effect.users.append((str(payload["user_id"]), str(group).lower() if group else None))
    elif event in _PROJECT_EVENTS:
        for key in ("path_with_namespace", "old_path_with_namespace"):
            if (repo := _ref(host, payload.get(key))):
                effect.repos.append(repo)
    elif event in ("group_destroy", "group_rename"):
        for key in ("full_path", "old_full_path", "path"):
            if isinstance(payload.get(key), str):
                effect.owners.append(payload[key].lower())
    elif event in ("user_destroy", "user_block") and payload.get("user_id") is not None:
        effect.users.append((str(payload["user_id"]), None))
    return effect
