"""Bitbucket Cloud: sign-in, read checks and webhooks.

Create an **OAuth consumer** in a workspace with the permissions *Account: Read* and
*Repositories: Read* only, and the callback URL ``<public URL>/auth/bitbucket/callback``.
Both are read-only. Access tokens last two hours and are renewed with a refresh token.

Bitbucket Server / Data Center is a different product with a different API and is not
covered here.

**The read check** is ``GET /2.0/repositories/{workspace}/{slug}`` as the user: Bitbucket
answers 403/404 for a private repository the user cannot read.

**Webhooks** must be created with a *secret*; Bitbucket then signs each delivery with
``X-Hub-Signature: sha256=<HMAC of the body>``. Unsigned deliveries are refused. Bitbucket
sends no webhook when a permission changes, so access changes are picked up by the
periodic re-check (at most 30 minutes) rather than at once.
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
    "BitbucketProvider",
    "BitbucketSettings",
    "interpret_event",
    "verify_webhook",
    "webhook_event",
]

PROVIDER = "bitbucket"
LABEL = "Bitbucket"
SETTINGS_KEY = "scm.bitbucket"
CLIENT_SECRET = "scm/bitbucket/client-secret"
WEBHOOK_SECRET = "scm/bitbucket/webhook-secret"


class BitbucketSettings(ProviderSettings):
    DEFAULT_WEB = "https://bitbucket.org"
    SELF_HOSTED = False

    @classmethod
    def default_api(cls, web: str) -> str:
        return "https://api.bitbucket.org/2.0"


Settings = BitbucketSettings


class BitbucketProvider(HttpProvider):
    name = PROVIDER
    label = LABEL

    def authorize_url(self, *, state: str, verifier: str, redirect_uri: str) -> str:
        # The callback URL is fixed on the consumer; Bitbucket takes no redirect_uri.
        query = {
            "client_id": self.settings.client_id,
            "response_type": "code",
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{self.settings.web_url}/site/oauth2/authorize?{urlencode(query)}"

    def exchange_code(self, code: str, *, verifier: str, redirect_uri: str) -> TokenBundle:
        return self._token_request(
            f"{self.settings.web_url}/site/oauth2/access_token",
            {"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
            basic=True,
        )

    def refresh(self, bundle: TokenBundle) -> TokenBundle:
        if not bundle.can_refresh:
            raise ScmError("the Bitbucket token cannot be renewed; sign in again")
        return self._token_request(
            f"{self.settings.web_url}/site/oauth2/access_token",
            {"grant_type": "refresh_token", "refresh_token": bundle.refresh_token},
            basic=True,
        )

    def current_user(self, access_token: str) -> ScmUser:
        response = self._get(f"{self.settings.api_url}/user", access_token)
        body = json_body(response) if response is not None and response.status_code == 200 else None
        # account_id is the immutable Atlassian account; the username can change.
        if not body or not body.get("account_id"):
            raise ScmError("Bitbucket did not return the signed-in account")
        login = body.get("username") or body.get("nickname") or body["account_id"]
        return ScmUser(str(body["account_id"]), str(login), body.get("display_name"))

    def org_member(self, access_token: str, workspace: str) -> bool | None:
        response = self._get(
            f"{self.settings.api_url}/user/permissions/workspaces",
            access_token,
            params={"q": f'workspace.slug="{workspace}"'},
        )
        if response is None or rate_limited(response) or response.status_code != 200:
            return None
        values = (json_body(response) or {}).get("values")
        if not isinstance(values, list):
            return None
        return any(
            str((v.get("workspace") or {}).get("slug", "")).lower() == workspace
            for v in values if isinstance(v, dict)
        )

    def can_read(self, access_token: str, repo: RepoRef) -> ReadAnswer:
        response = self._get(
            f"{self.settings.api_url}/repositories/{repo.owner}/{repo.name}", access_token
        )
        if response is None:
            return ReadAnswer.UNKNOWN
        if response.status_code == 200:
            return ReadAnswer.READABLE
        if response.status_code == 401:
            return ReadAnswer.TOKEN_INVALID
        if rate_limited(response):
            return ReadAnswer.UNKNOWN
        if response.status_code in (403, 404):
            return ReadAnswer.NOT_READABLE
        return ReadAnswer.UNKNOWN


# -------------------------------------------------------------------------- webhooks


def verify_webhook(secret: str, body: bytes, headers: Mapping[str, str]) -> bool:
    header = headers.get("x-hub-signature")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):])


def webhook_event(headers: Mapping[str, str], payload: dict[str, Any]) -> str:
    return headers.get("x-event-key", "")


def _ref(host: str, full_name: Any) -> RepoRef | None:
    if not isinstance(full_name, str):
        return None
    owner, _, name = full_name.lower().partition("/")
    return RepoRef(host, owner, name) if owner and name and "/" not in name else None


def interpret_event(event: str, payload: dict[str, Any], host: str) -> WebhookEffect:
    effect = WebhookEffect()
    repo = _ref(host, (payload.get("repository") or {}).get("full_name"))
    if event == "repo:push" and repo:
        for change in (payload.get("push") or {}).get("changes") or []:
            new = (change or {}).get("new") or {}
            # `new` is null when the branch was deleted.
            if new.get("type") == "branch" and new.get("name"):
                effect.pushes.append((repo, str(new["name"])))
    elif event in ("repo:updated", "repo:transfer", "repo:deleted") and repo:
        effect.repos.append(repo)
        old = ((payload.get("changes") or {}).get("full_name") or {}).get("old")
        if (previous := _ref(host, old)):
            effect.repos.append(previous)
    return effect
