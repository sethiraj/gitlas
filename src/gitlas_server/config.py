"""Server settings, read from the environment and nowhere else.

CONTEXT.md invariant 5: credentials come from the environment. The server keeps that
rule for its *root* material -- the database URL, the secret root key and the bootstrap
token -- and encrypts everything else (SCM tokens, LLM keys) under the root key in the
control plane. There is deliberately no config-file loader here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

__all__ = ["ServerConfig", "ServerConfigError"]

#: A bootstrap token shorter than this is refused rather than accepted weakly.
MIN_TOKEN_LENGTH = 32


class ServerConfigError(RuntimeError):
    """The environment is missing or has an unusable setting. The message names it."""


@dataclass(frozen=True)
class ServerConfig:
    #: SQLAlchemy URL of the control plane. Postgres in production
    #: (``postgresql+psycopg://...``); SQLite is accepted for development and tests.
    database_url: str
    #: The Gitlas vault (SQLite + graph files). Written only by the worker.
    vault_home: Path
    #: Server-managed clones of registered repositories.
    checkouts_dir: Path
    #: Root key for envelope encryption, base64url. None means secrets are unavailable;
    #: the server still starts and ``/api/health`` says so.
    secret_key: str | None = None
    #: The previous root key during a rotation, so old data keys can still be unwrapped.
    secret_key_previous: str | None = None
    #: Admin token for the G1 API. Replaced by real sign-in in G2. Unset = API closed.
    bootstrap_token: str | None = None
    #: Seconds between backstop fetches of every managed repository.
    backstop_seconds: int = 300
    #: How long a claimed job may run before another worker may reclaim it.
    job_lease_seconds: int = 1800

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ServerConfig:
        env = dict(os.environ if env is None else env)
        data_dir = Path(env.get("GITLAS_DATA_DIR", "./gitlas-data")).expanduser()
        url = env.get("GITLAS_DATABASE_URL") or f"sqlite:///{(data_dir / 'control.db').as_posix()}"
        token = env.get("GITLAS_BOOTSTRAP_TOKEN") or None
        if token is not None and len(token) < MIN_TOKEN_LENGTH:
            raise ServerConfigError(
                f"GITLAS_BOOTSTRAP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters; "
                "generate one with `gitlas-server bootstrap-token`"
            )
        return cls(
            database_url=url,
            vault_home=Path(env.get("GITLAS_HOME") or data_dir / "vault").expanduser(),
            checkouts_dir=Path(env.get("GITLAS_CHECKOUTS") or data_dir / "checkouts").expanduser(),
            secret_key=env.get("GITLAS_SECRET_KEY") or None,
            secret_key_previous=env.get("GITLAS_SECRET_KEY_PREVIOUS") or None,
            bootstrap_token=token,
            backstop_seconds=_int(env, "GITLAS_BACKSTOP_SECONDS", 300, minimum=30),
            job_lease_seconds=_int(env, "GITLAS_JOB_LEASE_SECONDS", 1800, minimum=60),
        )

    def redacted(self) -> dict[str, object]:
        """For logs and health output: shape, never values."""
        return {
            "database": self.database_url.split(":", 1)[0],
            "vault_home": str(self.vault_home),
            "checkouts_dir": str(self.checkouts_dir),
            "secret_key": "configured" if self.secret_key else "missing",
            "bootstrap_token": "configured" if self.bootstrap_token else "missing",
        }


def _int(env: dict[str, str], name: str, default: int, *, minimum: int) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ServerConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ServerConfigError(f"{name} must be >= {minimum}")
    return value
