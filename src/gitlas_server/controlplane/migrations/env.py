"""Alembic environment. Always driven programmatically by ``controlplane.db.upgrade``,
which hands over an open connection; there is no URL here and no alembic.ini."""

from __future__ import annotations

from alembic import context

from gitlas_server.controlplane.models import Base

target_metadata = Base.metadata


def run() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("run migrations through gitlas_server.controlplane.db.upgrade()")
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=connection.dialect.name == "sqlite",
    )
    with context.begin_transaction():
        context.run_migrations()


run()
