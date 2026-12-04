"""SCM providers: sign-in, the read checks behind the SCM ceiling, and webhooks.

Every provider module offers the same names, collected here in ``PROVIDERS``:

* ``PROVIDER``, ``LABEL``, ``SETTINGS_KEY``, ``CLIENT_SECRET``, ``WEBHOOK_SECRET``
* ``Settings`` (a ``base.ProviderSettings``) and a provider class (``base.HttpProvider``)
* ``verify_webhook(secret, body, headers)``, ``webhook_event(headers, payload)`` and
  ``interpret_event(event, payload, host)``

Routes, the worker and the CLI go through this module only, so adding a host is one new
module and one line below.
"""

from __future__ import annotations

from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from gitlas_server.controlplane.models import Setting
from gitlas_server.scm import azure, bitbucket, github, gitlab
from gitlas_server.scm.base import HttpProvider, ProviderSettings, ScmError

__all__ = [
    "PROVIDERS",
    "PUBLIC_URL_KEY",
    "ScmError",
    "configured",
    "load",
    "provider_class",
    "provider_settings",
    "public_url",
    "spec",
    "validate_public_url",
]

PROVIDERS: dict[str, ModuleType] = {m.PROVIDER: m for m in (github, gitlab, bitbucket, azure)}
_CLASSES: dict[str, type[HttpProvider]] = {
    github.PROVIDER: github.GitHubProvider,
    gitlab.PROVIDER: gitlab.GitLabProvider,
    bitbucket.PROVIDER: bitbucket.BitbucketProvider,
    azure.PROVIDER: azure.AzureDevOpsProvider,
}

#: Setting holding ``{"public_url": "https://gitlas.example.com"}``: the address browsers
#: and SCM hosts use to reach this server. OAuth redirects and webhook URLs derive from it.
PUBLIC_URL_KEY = "server"


def spec(name: str) -> ModuleType:
    try:
        return PROVIDERS[name]
    except KeyError:
        raise KeyError(f"unknown SCM provider {name!r}; one of {sorted(PROVIDERS)}") from None


def provider_class(name: str) -> type[HttpProvider]:
    spec(name)
    return _CLASSES[name]


def public_url(session: Session) -> str | None:
    row = session.get(Setting, PUBLIC_URL_KEY)
    value = (row.value or {}).get("public_url") if row else None
    return str(value).rstrip("/") if value else None


def validate_public_url(url: str) -> str:
    parts = urlsplit(url.strip())
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ValueError("the public URL must be https (http is accepted only for localhost)")
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("the public URL must be a plain origin, e.g. https://gitlas.example.com")
    if parts.path not in ("", "/"):
        raise ValueError("the public URL must be an origin without a path")
    return url.strip().rstrip("/")


def provider_settings(session: Session, name: str) -> ProviderSettings | None:
    row = session.get(Setting, spec(name).SETTINGS_KEY)
    if row is None or not row.value:
        return None
    return spec(name).Settings.from_dict(dict(row.value))


def configured(session: Session) -> list[str]:
    """Providers with settings stored, in registry order."""
    keys = {m.SETTINGS_KEY: n for n, m in PROVIDERS.items()}
    stored = set(session.scalars(select(Setting.key).where(Setting.key.in_(keys))))
    return [name for name, module in PROVIDERS.items() if module.SETTINGS_KEY in stored]


def load(runtime: Any, session: Session, name: str) -> HttpProvider | None:
    """The configured provider, or None when sign-in through it is not set up.

    The client secret is read from the secret store only when a token request needs it.
    """
    module = spec(name)
    settings = provider_settings(session, name)
    if settings is None or not runtime.secrets.available:
        return None
    if runtime.secrets.describe(session, module.CLIENT_SECRET) is None:
        return None

    def client_secret() -> str:
        with runtime.session() as s:
            return runtime.secrets.reveal(
                s, module.CLIENT_SECRET, actor="gitlas-server", purpose=f"{name} oauth"
            )

    return _CLASSES[name](
        settings, client_secret, transport=getattr(runtime, "http_transport", None)
    )
