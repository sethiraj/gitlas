"""The audit log. Append-only; written in the same transaction as the action it records,
so an action that committed is always logged and a logged action always committed."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gitlas_server.controlplane.models import AuditEvent

__all__ = ["recent", "record"]

#: Keys that must never appear in an audit detail, whatever a caller passes.
_FORBIDDEN = {"value", "secret", "plaintext", "password", "token", "key"}


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    target: str | None = None,
    **detail: Any,
) -> None:
    leaked = _FORBIDDEN & set(detail)
    if leaked:
        raise ValueError(f"audit detail may not carry {sorted(leaked)}")
    session.add(AuditEvent(actor=actor, action=action, target=target, detail=detail))


def recent(session: Session, *, limit: int = 100, action: str | None = None) -> list[AuditEvent]:
    query = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(max(1, min(limit, 1000)))
    if action:
        query = query.where(AuditEvent.action == action)
    return list(session.scalars(query))
