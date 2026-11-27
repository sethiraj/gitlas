"""Server fixtures. SQLite by default; set GITLAS_TEST_DATABASE_URL to a disposable
Postgres (it is wiped first) to run the same tests against it."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from gitlas_server.config import ServerConfig
from gitlas_server.runtime import Runtime
from gitlas_server.secrets import generate_root_key

TOKEN = "t" * 40
PG_URL = os.environ.get("GITLAS_TEST_DATABASE_URL")


def _reset_postgres(url: str) -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture
def server_config(tmp_path) -> ServerConfig:
    if PG_URL:
        _reset_postgres(PG_URL)
    return ServerConfig(
        database_url=PG_URL or f"sqlite:///{(tmp_path / 'control.db').as_posix()}",
        vault_home=tmp_path / "vault",
        checkouts_dir=tmp_path / "checkouts",
        secret_key=generate_root_key(),
        bootstrap_token=TOKEN,
    )


@pytest.fixture
def runtime(server_config) -> Runtime:
    rt = Runtime(server_config)
    rt.migrate()
    yield rt
    rt.engine.dispose()
