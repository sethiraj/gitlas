"""Azure DevOps Services: sign-in through Microsoft Entra ID, read checks and webhooks.

Azure DevOps' own OAuth apps are deprecated, so sign-in uses **Microsoft Entra ID**
(OAuth 2.0 v2 with PKCE). Register an app in the organisation's tenant with the redirect
URI ``<public URL>/auth/azure/callback`` and the delegated Azure DevOps permission
``vso.code`` (read source code; it cannot write). The tenant is required and must be a
specific tenant: only accounts in it can sign in at all.

**Identity** is the Azure DevOps profile id (a GUID), which does not change. The login is
the profile's e-mail address, so an admin pre-provisions people by e-mail.

**The read check** is ``GET {org}/{project}/_apis/git/repositories/{repo}`` as the user.
Azure DevOps answers *401* both for a bad token and for "you may not see this project",
so a 401 is settled by asking for the user's own profile: if that works the token is
fine and the answer is "not readable".

**Webhooks** are Service Hooks ("Web Hooks" consumer), which cannot sign a payload. Set
*Basic authentication* with any user name and the webhook secret as the password; the
server compares the password in constant time and refuses anything else. Service hooks
report no permission changes, so those are picked up by the periodic re-check.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlencode

from gitlas_server.scm.base import (
    AZURE_HOST,
    HttpProvider,
    ProviderSettings,
    ReadAnswer,
    RepoRef,
    ScmError,
    ScmUser,
    TokenBundle,
    WebhookEffect,
    json_body,
    parse_repo_url,
    pkce_challenge,
    rate_limited,
)

__all__ = [
    "CLIENT_SECRET",
    "LABEL",
    "PROVIDER",
    "SETTINGS_KEY",
    "WEBHOOK_SECRET",
    "AzureDevOpsProvider",
    "AzureDevOpsSettings",
    "interpret_event",
    "verify_webhook",
    "webhook_event",
]

PROVIDER = "azure"
LABEL = "Azure DevOps"
SETTINGS_KEY = "scm.azure"
CLIENT_SECRET = "scm/azure/client-secret"
WEBHOOK_SECRET = "scm/azure/webhook-secret"
AUTHORITY = "https://login.microsoftonline.com"
PROFILE_API = "https://app.vssps.visualstudio.com/_apis"
#: The Azure DevOps resource; ``vso.code`` is read-only access to code.
DEFAULT_SCOPES = ("499b84ac-1321-427f-aa17-267ca6975798/vso.code", "offline_access")
API_VERSION = "7.1"
_ZERO_SHA = "0" * 40
_TENANT = re.compile(r"^(?:[0-9a-fA-F-]{36}|[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,})$")


class AzureDevOpsSettings(ProviderSettings):
    DEFAULT_WEB = "https://dev.azure.com"
    SELF_HOSTED = False
    USES_TENANT = True

    @classmethod
    def default_api(cls, web: str) -> str:
        return "https://dev.azure.com"

    @classmethod
    def check_tenant(cls, tenant: str | None) -> str | None:
        tenant = (tenant or "").strip()
        if not tenant:
            raise ValueError("tenant is required (your Entra tenant id or domain)")
        if tenant.lower() in ("common", "organizations", "consumers") or not _TENANT.match(tenant):
            raise ValueError(
                "tenant must be your organisation's tenant id or domain, not a multi-tenant "
                "alias: it is what restricts sign-in to your organisation"
            )
        return tenant


Settings = AzureDevOpsSettings


class AzureDevOpsProvider(HttpProvider):
    name = PROVIDER
    label = LABEL

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._profiles: dict[str, str] = {}

    @property
    def host(self) -> str:
        return AZURE_HOST

    @property
    def _oauth(self) -> str:
        return f"{AUTHORITY}/{self.settings.tenant}/oauth2/v2.0"

    @property
    def _scope(self) -> str:
        return " ".join(self.settings.scopes or DEFAULT_SCOPES)

    # ------------------------------------------------------------------- sign-in

    def authorize_url(self, *, state: str, verifier: str, redirect_uri: str) -> str:
        query = {
            "client_id": self.settings.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": self._scope,
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        }
        return f"{self._oauth}/authorize?{urlencode(query)}"

    def exchange_code(self, code: str, *, verifier: str, redirect_uri: str) -> TokenBundle:
        return self._token_request(
            f"{self._oauth}/token",
            {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
             "code_verifier": verifier, "scope": self._scope},
        )

    def refresh(self, bundle: TokenBundle) -> TokenBundle:
        if not bundle.can_refresh:
            raise ScmError("the Azure DevOps token cannot be renewed; sign in again")
        return self._token_request(
            f"{self._oauth}/token",
            {"grant_type": "refresh_token", "refresh_token": bundle.refresh_token,
             "scope": self._scope},
        )

    def _profile(self, access_token: str):
        return self._get(
            f"{PROFILE_API}/profile/profiles/me", access_token,
            params={"api-version": API_VERSION},
        )

    def current_user(self, access_token: str) -> ScmUser:
        response = self._profile(access_token)
        body = json_body(response) if response is not None and response.status_code == 200 else None
        if not body or not body.get("id"):
            raise ScmError("Azure DevOps did not return the signed-in account")
        login = body.get("emailAddress") or body.get("publicAlias") or body["id"]
        self._profiles[access_token] = str(body["id"])
        return ScmUser(str(body["id"]), str(login).lower(), body.get("displayName"))

    def org_member(self, access_token: str, org: str) -> bool | None:
        member_id = self._profiles.get(access_token)
        if member_id is None:
            try:
                member_id = self.current_user(access_token).host_user_id
            except ScmError:
                return None
        response = self._get(
            f"{PROFILE_API}/accounts", access_token,
            params={"memberId": member_id, "api-version": API_VERSION},
        )
        if response is None or rate_limited(response) or response.status_code != 200:
            return None
        accounts = (json_body(response) or {}).get("value")
        if not isinstance(accounts, list):
            return None
        return any(
            str(a.get("accountName", "")).lower() == org for a in accounts if isinstance(a, dict)
        )

    # --------------------------------------------------------------- read checks

    def can_read(self, access_token: str, repo: RepoRef) -> ReadAnswer:
        org, _, project = repo.owner.partition("/")
        if not org or not project:
            return ReadAnswer.NOT_READABLE
        response = self._get(
            f"{self.settings.api_url}/{quote(org)}/{quote(project)}"
            f"/_apis/git/repositories/{quote(repo.name)}",
            access_token,
            params={"api-version": API_VERSION},
        )
        if response is None:
            return ReadAnswer.UNKNOWN
        if response.status_code == 200 and json_body(response) is not None:
            return ReadAnswer.READABLE
        # 203 is Azure DevOps' "here is a sign-in page instead": the token was not taken.
        if response.status_code in (401, 203):
            return self._settle_401(access_token)
        if rate_limited(response):
            return ReadAnswer.UNKNOWN
        if response.status_code in (403, 404):
            return ReadAnswer.NOT_READABLE
        return ReadAnswer.UNKNOWN

    def _settle_401(self, access_token: str) -> ReadAnswer:
        profile = self._profile(access_token)
        if profile is None or rate_limited(profile):
            return ReadAnswer.UNKNOWN
        if profile.status_code == 200 and json_body(profile) is not None:
            return ReadAnswer.NOT_READABLE  # the token works; this repository is refused
        if profile.status_code in (401, 203):
            return ReadAnswer.TOKEN_INVALID
        return ReadAnswer.UNKNOWN


# -------------------------------------------------------------------------- webhooks


def verify_webhook(secret: str, body: bytes, headers: Mapping[str, str]) -> bool:
    """Basic authentication with the webhook secret as the password."""
    scheme, _, encoded = (headers.get("authorization") or "").partition(" ")
    if not secret or scheme.lower() != "basic" or not encoded:
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    _user, sep, password = decoded.partition(":")
    return bool(sep) and hmac.compare_digest(secret.encode("utf-8"), password.encode("utf-8"))


def webhook_event(headers: Mapping[str, str], payload: dict[str, Any]) -> str:
    return str(payload.get("eventType") or "")


def interpret_event(event: str, payload: dict[str, Any], host: str) -> WebhookEffect:
    effect = WebhookEffect()
    resource = payload.get("resource") or {}
    repository = resource.get("repository") or {}
    repo = parse_repo_url(str(repository.get("remoteUrl") or ""))
    if repo is not None and repo.host != AZURE_HOST:
        repo = None
    if event == "git.push" and repo:
        for update in resource.get("refUpdates") or []:
            name = str((update or {}).get("name") or "")
            if name.startswith("refs/heads/") and update.get("newObjectId") != _ZERO_SHA:
                effect.pushes.append((repo, name[len("refs/heads/"):]))
    elif event in ("git.repo.deleted", "git.repo.renamed", "git.repo.statuschanged") and repo:
        effect.repos.append(repo)
    return effect
