"""The Alembic history must produce exactly the schema the models describe."""

from __future__ import annotations

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from gitlas_server.controlplane import db
from gitlas_server.controlplane.models import Base


def test_migrations_match_models(runtime):
    with runtime.engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migrations disagree; add a revision: {diff}"


def test_upgrade_is_idempotent(runtime):
    runtime.migrate()
    assert db.current_revision(runtime.engine) == "0002"
