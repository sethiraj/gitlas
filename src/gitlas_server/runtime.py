"""Shared wiring for the API and the worker: one config, one engine, one secret store."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from gitlas.settings import GitlasConfig
from gitlas_server.config import ServerConfig
from gitlas_server.controlplane import db
from gitlas_server.controlplane.models import Setting
from gitlas_server.secrets import SecretStore

__all__ = ["Runtime", "core_config"]

CORE_SETTINGS_KEY = "core"


@dataclass
class Runtime:
    config: ServerConfig
    #: httpx transport for calls to SCM hosts. None in production; tests inject a fake.
    http_transport: Any = None

    @cached_property
    def engine(self) -> Engine:
        return db.make_engine(self.config.database_url)

    @cached_property
    def sessions(self) -> sessionmaker[Session]:
        return db.sessions(self.engine)

    @cached_property
    def secrets(self) -> SecretStore:
        return SecretStore.from_config(self.config.secret_key, self.config.secret_key_previous)

    def migrate(self) -> None:
        db.upgrade(self.engine)

    def session(self):
        return db.session_scope(self.sessions)

    def core_config(self) -> GitlasConfig:
        with self.session() as session:
            return core_config(session)


def core_config(session: Session) -> GitlasConfig:
    """The admin's core settings overlay, always with ``server_mode`` on.

    Server mode is not a setting an admin may turn off: on a server the working tree is a
    managed clone, and treating it as the caller's own work would be wrong for everyone.
    """
    row = session.get(Setting, CORE_SETTINGS_KEY)
    base = GitlasConfig.from_dict(row.value if row else {})
    return replace(base, server_mode=True)
