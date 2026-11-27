"""Envelope encryption for SCM tokens, LLM keys and anything else the server must hold.

Design (plan section 5):

* A **root key** comes from the environment (``GITLAS_SECRET_KEY``) and is never stored.
* Each secret gets its own random 256-bit **data key**. The value is sealed with
  AES-256-GCM under the data key; the data key is sealed with AES-256-GCM under the root
  key. Only ciphertext, nonces and the wrapped data key reach the database.
* Both seals bind the secret's **name** as associated data, so ciphertext copied from one
  row into another fails to open instead of quietly yielding the wrong credential.
* Values are **write-only** from every API surface. ``reveal`` exists for the worker and
  the answer pipeline, and every call to it is audited with who asked and why.
* **Rotation**: set the new key as ``GITLAS_SECRET_KEY`` and the old one as
  ``GITLAS_SECRET_KEY_PREVIOUS``, run ``gitlas-server secret rotate``, then drop the old
  key. Only data keys are rewrapped; secret values are never decrypted in bulk.

A KMS or HashiCorp Vault backend can replace ``RootKey`` later behind the same calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
from dataclasses import dataclass
from datetime import datetime

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.orm import Session

from gitlas_server import audit
from gitlas_server.controlplane.models import Secret, now

__all__ = ["RootKey", "SecretError", "SecretInfo", "SecretStore", "generate_root_key"]

_NAME = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,199}$")
_VERSION = b"gitlas-secret:v1:"
#: The largest value accepted. Credentials are small; a megabyte is a mistake.
MAX_SECRET_BYTES = 64 * 1024


class SecretError(RuntimeError):
    """A secret could not be stored or opened. Never carries the value."""


def generate_root_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


@dataclass(frozen=True)
class RootKey:
    key: bytes

    @classmethod
    def parse(cls, encoded: str) -> RootKey:
        try:
            raw = base64.urlsafe_b64decode(encoded.strip() + "=" * (-len(encoded.strip()) % 4))
        except (binascii.Error, ValueError) as exc:
            raise SecretError("GITLAS_SECRET_KEY is not valid base64") from exc
        if len(raw) != 32:
            raise SecretError(
                "GITLAS_SECRET_KEY must decode to 32 bytes; "
                "generate one with `gitlas-server keygen`"
            )
        return cls(raw)

    @property
    def key_id(self) -> str:
        """A fingerprint that identifies the key without revealing anything about it."""
        return hashlib.sha256(b"gitlas-root-key-id:" + self.key).hexdigest()[:16]

    def __repr__(self) -> str:  # never print key material, even in a traceback
        return f"RootKey(key_id={self.key_id})"


@dataclass(frozen=True)
class SecretInfo:
    """Everything about a secret except its value. This is what APIs return."""

    name: str
    kind: str
    key_id: str
    created_at: datetime
    updated_at: datetime
    updated_by: str
    last_used_at: datetime | None
    last_used_by: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "configured": True,
            "key_id": self.key_id,
            "created_at": self.created_at.isoformat() + "Z",
            "updated_at": self.updated_at.isoformat() + "Z",
            "updated_by": self.updated_by,
            "last_used_at": self.last_used_at.isoformat() + "Z" if self.last_used_at else None,
            "last_used_by": self.last_used_by,
        }


def _aad(name: str, part: bytes) -> bytes:
    return _VERSION + part + b":" + name.encode("utf-8")


class SecretStore:
    """Seal, list, reveal (audited) and rotate secrets inside a caller's transaction."""

    def __init__(self, root: RootKey | None, previous: RootKey | None = None) -> None:
        self._root = root
        self._previous = previous

    @classmethod
    def from_config(cls, secret_key: str | None, previous: str | None = None) -> SecretStore:
        return cls(
            RootKey.parse(secret_key) if secret_key else None,
            RootKey.parse(previous) if previous else None,
        )

    @property
    def available(self) -> bool:
        return self._root is not None

    def _require_root(self) -> RootKey:
        if self._root is None:
            raise SecretError("secrets are unavailable: GITLAS_SECRET_KEY is not set")
        return self._root

    # ---------------------------------------------------------------------- write

    def put(
        self, session: Session, name: str, value: str, *, actor: str, kind: str = "generic"
    ) -> SecretInfo:
        if not _NAME.match(name):
            raise SecretError(
                "secret names are lower-case letters, digits and . _ / - (max 200)"
            )
        data = value.encode("utf-8")
        if not data:
            raise SecretError("refusing to store an empty secret")
        if len(data) > MAX_SECRET_BYTES:
            raise SecretError(f"secret exceeds {MAX_SECRET_BYTES} bytes")
        root = self._require_root()

        data_key = AESGCM.generate_key(bit_length=256)
        nonce, wrap_nonce = os.urandom(12), os.urandom(12)
        ciphertext = AESGCM(data_key).encrypt(nonce, data, _aad(name, b"value"))
        wrapped = AESGCM(root.key).encrypt(wrap_nonce, data_key, _aad(name, b"key"))

        row = session.get(Secret, name)
        created = row is None
        if row is None:
            row = Secret(name=name, created_at=now())
            session.add(row)
        row.kind = kind
        row.ciphertext, row.nonce = ciphertext, nonce
        row.wrapped_key, row.wrap_nonce = wrapped, wrap_nonce
        row.key_id = root.key_id
        row.updated_at, row.updated_by = now(), actor
        audit.record(
            session,
            actor=actor,
            action="secret.create" if created else "secret.update",
            target=name,
            kind=kind,
            key_id=root.key_id,
        )
        session.flush()
        return _info(row)

    def delete(self, session: Session, name: str, *, actor: str) -> bool:
        row = session.get(Secret, name)
        if row is None:
            return False
        session.delete(row)
        audit.record(session, actor=actor, action="secret.delete", target=name)
        return True

    # ----------------------------------------------------------------------- read

    def list(self, session: Session) -> list[SecretInfo]:
        return [_info(row) for row in session.scalars(select(Secret).order_by(Secret.name))]

    def describe(self, session: Session, name: str) -> SecretInfo | None:
        row = session.get(Secret, name)
        return _info(row) if row else None

    def reveal(self, session: Session, name: str, *, actor: str, purpose: str) -> str:
        """Decrypt one value for immediate use. Audited; never call this to display."""
        if not purpose:
            raise SecretError("reveal requires a purpose for the audit log")
        row = session.get(Secret, name)
        if row is None:
            raise SecretError(f"no secret named {name!r}")
        data_key = self._unwrap(row)
        try:
            value = AESGCM(data_key).decrypt(row.nonce, row.ciphertext, _aad(name, b"value"))
        except InvalidTag as exc:
            raise SecretError(f"secret {name!r} failed integrity check") from exc
        row.last_used_at, row.last_used_by = now(), actor
        audit.record(session, actor=actor, action="secret.decrypt", target=name, purpose=purpose)
        return value.decode("utf-8")

    # ------------------------------------------------------------------- rotation

    def rotate(self, session: Session, *, actor: str) -> int:
        """Rewrap every data key not already under the current root. Returns the count."""
        root = self._require_root()
        rotated = 0
        for row in session.scalars(select(Secret).where(Secret.key_id != root.key_id)):
            data_key = self._unwrap(row)
            row.wrap_nonce = os.urandom(12)
            row.wrapped_key = AESGCM(root.key).encrypt(
                row.wrap_nonce, data_key, _aad(row.name, b"key")
            )
            row.key_id = root.key_id
            rotated += 1
        audit.record(
            session, actor=actor, action="secret.rotate", key_id=root.key_id, count=rotated
        )
        return rotated

    def _unwrap(self, row: Secret) -> bytes:
        candidates = [k for k in (self._root, self._previous) if k is not None]
        if not candidates:
            raise SecretError("secrets are unavailable: GITLAS_SECRET_KEY is not set")
        for key in candidates:
            if key.key_id == row.key_id:
                try:
                    return AESGCM(key.key).decrypt(
                        row.wrap_nonce, row.wrapped_key, _aad(row.name, b"key")
                    )
                except InvalidTag as exc:
                    raise SecretError(f"secret {row.name!r} failed integrity check") from exc
        raise SecretError(
            f"secret {row.name!r} was sealed under root key {row.key_id}, which is not "
            "configured; set it as GITLAS_SECRET_KEY_PREVIOUS and run `secret rotate`"
        )


def _info(row: Secret) -> SecretInfo:
    return SecretInfo(
        name=row.name,
        kind=row.kind,
        key_id=row.key_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        updated_by=row.updated_by,
        last_used_at=row.last_used_at,
        last_used_by=row.last_used_by,
    )
