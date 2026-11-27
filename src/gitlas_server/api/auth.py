"""Authentication and authorisation for the HTTP API.

Two kinds of bearer token are accepted:

* **Space tokens** (``gls_<id>_<secret>``) bound to one user and one Space. The role is
  re-read from the membership on every request (``policy.authenticate``).
* The **bootstrap operator token** from ``GITLAS_BOOTSTRAP_TOKEN``: unscoped, for whoever
  runs the server. Optional once users exist.

Every route declares the capability it needs; the decision itself is ``policy``'s.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import HTTPException, Request, status

from gitlas_server import policy
from gitlas_server.policy import Capability, Principal

__all__ = ["requires"]

_CHALLENGE = {"WWW-Authenticate": "Bearer"}


def _principal(request: Request) -> Principal:
    runtime = request.app.state.runtime
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", _CHALLENGE)
    with runtime.session() as session:
        principal = policy.authenticate(
            session, presented.strip(), bootstrap_token=runtime.config.bootstrap_token
        )
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token", _CHALLENGE)
    return principal


def requires(capability: Capability) -> Callable[[Request], Principal]:
    """A dependency that authenticates and then checks one capability."""

    def dependency(request: Request) -> Principal:
        principal = _principal(request)
        if not principal.can(capability):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"your role ({principal.role.value}) does not include {capability.value}",
            )
        return principal

    dependency.__name__ = f"requires_{capability.value}"
    return dependency
