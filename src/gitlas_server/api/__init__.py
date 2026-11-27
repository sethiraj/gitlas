"""The HTTP API. G1 is read-only; writes arrive with real sign-in and RBAC in G2."""

from gitlas_server.api.app import create_app

__all__ = ["create_app"]
