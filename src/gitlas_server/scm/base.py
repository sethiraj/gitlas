"""What every SCM provider offers the server, and the types they exchange.

A provider answers three questions, always from the host's own API and never from
anything an administrator typed:

* **Who is this?** -- the OAuth sign-in flow and the signed-in account.
* **May they read this repository?** -- the SCM ceiling (``policy.readable_on_scm``).
* **What just changed?** -- signed webhooks: pushes and permission changes.

Read answers are tri-state on purpose. ``UNKNOWN`` (the host is down, rate limited, or
answered something unexpected) writes nothing, so a cached answer simply ages out and
source is refused. An outage can make Gitlas deny access; it can never make it allow.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, ClassVar
from urllib.parse import unquote, urlsplit

import httpx

from gitlas_server.controlplane.models import now

__all__ = [
    "HttpProvider",
    "ProviderSettings",
    "ReadAnswer",
    "RepoRef",
    "ScmError",
    "ScmUser",
    "TokenBundle",
    "WebhookEffect",
    "check_url",
    "owner_covers",
    "parse_repo_url",
    "pkce_challenge",
]


class ScmError(RuntimeError):
    """The SCM host could not be reached or refused the request. Never carries a token."""


class ReadAnswer(StrEnum):
    READABLE = "readable"
    NOT_READABLE = "not_readable"
    #: The host rejected the credential itself: refresh it or ask the user to sign in.
    TOKEN_INVALID = "token_invalid"
    #: No usable answer (outage, rate limit). Write nothing; let the cache expire.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ScmUser:
    """An account on the host. ``host_user_id`` is immutable; ``login`` is not."""

    host_user_id: str
    login: str
    name: str | None = None


@dataclass(frozen=True)
class RepoRef:
    """A repository on a host, normalised for comparison (lower-case, no ``.git``).

    ``owner`` is everything above the repository: ``acme`` on GitHub and Bitbucket,
    ``acme/platform`` for a GitLab subgroup, ``org/project`` on Azure DevOps.
    """

    host: str
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


_SCP = re.compile(r"^(?:[\w.-]+@)?(?P<host>[\w.-]+):(?P<path>[^/].*)$")


AZURE_HOST = "dev.azure.com"


def parse_repo_url(url: str) -> RepoRef | None:
    """Understand the clone URLs of every supported host.

    ``https://host/o/r(.git)``, ``ssh://git@host/o/r.git``, ``git@host:o/r.git``, GitLab
    subgroups (``host/group/sub/repo``), and Azure DevOps in its three spellings
    (``dev.azure.com/org/project/_git/repo``, ``org.visualstudio.com/project/_git/repo``,
    ``git@ssh.dev.azure.com:v3/org/project/repo``), all normalised to ``dev.azure.com``.
    """
    url = url.strip()
    if "://" in url:
        parts = urlsplit(url)
        host, path = (parts.hostname or ""), parts.path
    else:
        match = _SCP.match(url)
        if not match:
            return None
        host, path = match["host"], match["path"]
    host = host.lower()
    segments = [unquote(s).lower() for s in path.strip("/").split("/") if s]
    if not host:
        return None

    if host in ("ssh.dev.azure.com", "vs-ssh.visualstudio.com"):
        if len(segments) == 4 and segments[0] == "v3":
            return RepoRef(AZURE_HOST, f"{segments[1]}/{segments[2]}", segments[3])
        return None
    if host == AZURE_HOST:
        if len(segments) == 4 and segments[2] == "_git":
            return RepoRef(AZURE_HOST, f"{segments[0]}/{segments[1]}", segments[3])
        return None
    if host.endswith(".visualstudio.com"):
        org = host.split(".", 1)[0]
        if segments[:1] == ["defaultcollection"]:
            segments = segments[1:]
        if len(segments) == 3 and segments[1] == "_git":
            return RepoRef(AZURE_HOST, f"{org}/{segments[0]}", segments[2])
        return None

    if len(segments) < 2 or "_git" in segments:
        return None
    name = segments[-1].removesuffix(".git")
    if not name:
        return None
    return RepoRef(host, "/".join(segments[:-1]), name)


def owner_covers(owner: str, repo_owner: str) -> bool:
    """`owner` is `repo_owner` or one of its parent groups (GitLab subgroups nest)."""
    return repo_owner == owner or repo_owner.startswith(owner + "/")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def check_url(url: str) -> str:
    """An https URL (http only for localhost), without credentials. Trailing / removed."""
    parts = urlsplit(url.strip())
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ValueError(f"{url!r} must be an https URL")
    if not parts.hostname or parts.username or parts.password:
        raise ValueError(f"{url!r} is not a plain host URL")
    return url.strip().rstrip("/")


@dataclass(frozen=True)
class ProviderSettings:
    """A provider's settings (``scm.<provider>``). Nothing here is secret.

    ``allowed_orgs`` means GitHub organisations, GitLab groups, Bitbucket workspaces or
    Azure DevOps organisations: when set, only their members may sign in, members are
    provisioned on first sign-in, and losing membership disables the user.
    """

    client_id: str
    web_url: str
    api_url: str
    allowed_orgs: tuple[str, ...] = ()
    scopes: tuple[str, ...] = ()
    #: Microsoft Entra tenant (Azure DevOps only).
    tenant: str | None = None

    DEFAULT_WEB: ClassVar[str] = ""
    #: False for cloud-only hosts (Bitbucket Cloud, Azure DevOps Services).
    SELF_HOSTED: ClassVar[bool] = True
    USES_TENANT: ClassVar[bool] = False

    @classmethod
    def default_api(cls, web: str) -> str:
        raise NotImplementedError

    @classmethod
    def check_tenant(cls, tenant: str | None) -> str | None:
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProviderSettings:
        keys = {"client_id", "web_url", "api_url", "allowed_orgs", "scopes"}
        if cls.USES_TENANT:
            keys.add("tenant")
        unknown = set(data) - keys
        if unknown:
            raise ValueError(f"unknown settings: {sorted(unknown)}")
        client_id = str(data.get("client_id") or "").strip()
        if not client_id:
            raise ValueError("client_id is required")
        web = check_url(str(data.get("web_url") or cls.DEFAULT_WEB))
        if not cls.SELF_HOSTED and web != cls.DEFAULT_WEB:
            raise ValueError(f"only {cls.DEFAULT_WEB} is supported for this provider")
        api = check_url(str(data.get("api_url") or cls.default_api(web)))
        return cls(
            client_id=client_id,
            web_url=web,
            api_url=api,
            allowed_orgs=tuple(o.strip().lower() for o in data.get("allowed_orgs") or () if o),
            scopes=tuple(s.strip() for s in data.get("scopes") or () if s),
            tenant=cls.check_tenant(data.get("tenant")),
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "client_id": self.client_id,
            "web_url": self.web_url,
            "api_url": self.api_url,
            "allowed_orgs": list(self.allowed_orgs),
            "scopes": list(self.scopes),
        }
        if self.tenant:
            data["tenant"] = self.tenant
        return data

    @property
    def host(self) -> str:
        return (urlsplit(self.web_url).hostname or "").lower()


class HttpProvider:
    """What every provider shares: one HTTP client, token requests, API calls.

    Subclasses set ``name`` and ``label`` and implement ``authorize_url``,
    ``exchange_code``, ``refresh``, ``current_user``, ``org_member`` and ``can_read``.
    """

    name: ClassVar[str] = ""
    label: ClassVar[str] = ""

    def __init__(
        self,
        settings: ProviderSettings,
        client_secret: Callable[[], str],
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        #: Fetched only when a token request needs it: every decryption is audited, and a
        #: read check never needs the client secret at all.
        self._client_secret = client_secret
        self._http = httpx.Client(
            timeout=httpx.Timeout(10.0),
            transport=transport,
            follow_redirects=False,
            headers={"User-Agent": "gitlas-server"},
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(host={self.host!r})"

    @property
    def host(self) -> str:
        return self.settings.host

    def close(self) -> None:
        self._http.close()

    def _token_request(self, url: str, fields: dict[str, Any], *, basic: bool = False):
        data = dict(fields)
        auth = None
        if basic:
            auth = (self.settings.client_id, self._client_secret())
        else:
            data |= {"client_id": self.settings.client_id, "client_secret": self._client_secret()}
        try:
            response = self._http.post(
                url, data=data, auth=auth, headers={"Accept": "application/json"}
            )
        except httpx.HTTPError as exc:
            raise ScmError(f"{self.label} could not be reached ({type(exc).__name__})") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if response.status_code != 200 or "error" in body:
            # Only the error *code*: descriptions can echo request fields.
            reason = str(body.get("error", response.status_code))[:64]
            raise ScmError(f"{self.label} refused the sign-in ({reason})")
        return TokenBundle.from_response(body)

    def _get(
        self,
        url: str,
        access_token: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response | None:
        """GET as the user. None when the host could not be reached at all."""
        try:
            return self._http.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {access_token}", **(headers or {})},
            )
        except httpx.HTTPError:
            return None


def rate_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.headers.get("x-ratelimit-remaining") == "0":
        return True
    return "retry-after" in response.headers


def json_body(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


@dataclass(frozen=True)
class TokenBundle:
    """An OAuth access token and, for expiring tokens, how to renew it.

    Stored only as an envelope-encrypted secret (``secrets.SecretStore``). ``repr`` never
    shows a token, so one cannot leak through a log line or a traceback.
    """

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None

    #: Renew this long before the host would expire the token.
    MARGIN = timedelta(minutes=5)

    @classmethod
    def from_response(cls, body: dict[str, object]) -> TokenBundle:
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise ScmError("the host returned no access token")
        refresh = body.get("refresh_token")

        def after(key: str) -> datetime | None:
            seconds = body.get(key)
            return now() + timedelta(seconds=int(seconds)) if seconds else None

        return cls(
            access_token=access,
            refresh_token=refresh if isinstance(refresh, str) and refresh else None,
            expires_at=after("expires_in"),
            refresh_expires_at=after("refresh_token_expires_in"),
        )

    @property
    def needs_refresh(self) -> bool:
        return self.expires_at is not None and now() >= self.expires_at - self.MARGIN

    @property
    def can_refresh(self) -> bool:
        if not self.refresh_token:
            return False
        return self.refresh_expires_at is None or now() < self.refresh_expires_at

    def dumps(self) -> str:
        def iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        return json.dumps(
            {
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "expires_at": iso(self.expires_at),
                "refresh_expires_at": iso(self.refresh_expires_at),
            }
        )

    @classmethod
    def loads(cls, raw: str) -> TokenBundle:
        data = json.loads(raw)

        def parse(value: str | None) -> datetime | None:
            return datetime.fromisoformat(value) if value else None

        return cls(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=parse(data.get("expires_at")),
            refresh_expires_at=parse(data.get("refresh_expires_at")),
        )


@dataclass
class WebhookEffect:
    """What a verified webhook delivery asks the server to do."""

    #: (repository, branch) pairs that received commits: queue a sync.
    pushes: list[tuple[RepoRef, str]] = field(default_factory=list)
    #: Repositories whose readers may have changed: forget every cached answer for them.
    repos: list[RepoRef] = field(default_factory=list)
    #: (host user id, owner or None for every owner): forget that user's answers.
    users: list[tuple[str, str | None]] = field(default_factory=list)
    #: Owners (orgs/accounts) whose every repository's answers must be forgotten.
    owners: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.pushes or self.repos or self.users or self.owners)
