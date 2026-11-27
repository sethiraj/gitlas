"""Envelope encryption: ciphertext only at rest, tamper-evident, audited, rotatable."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from gitlas_server.controlplane.models import AuditEvent, Secret
from gitlas_server.secrets import RootKey, SecretError, SecretStore, generate_root_key

VALUE = "fake-scm-token-for-tests-0123456789"


def test_round_trip_and_nothing_readable_at_rest(runtime):
    store = runtime.secrets
    with runtime.session() as s:
        store.put(s, "scm/github", VALUE, actor="alice", kind="scm-token")
    with runtime.session() as s:
        row = s.get(Secret, "scm/github")
        for blob in (row.ciphertext, row.wrapped_key, row.nonce):
            assert VALUE.encode() not in blob
        assert row.key_id == RootKey.parse(runtime.config.secret_key).key_id
        assert store.reveal(s, "scm/github", actor="worker", purpose="clone") == VALUE


def test_metadata_never_contains_the_value(runtime):
    with runtime.session() as s:
        info = runtime.secrets.put(s, "llm/anthropic", VALUE, actor="alice")
        listed = runtime.secrets.list(s)
    assert VALUE not in repr(info) and VALUE not in str(info.as_dict())
    assert [i.name for i in listed] == ["llm/anthropic"]


def test_every_write_and_decrypt_is_audited_without_the_value(runtime):
    with runtime.session() as s:
        runtime.secrets.put(s, "a", VALUE, actor="alice")
    with runtime.session() as s:
        runtime.secrets.reveal(s, "a", actor="worker", purpose="clone acme/api")
    with runtime.session() as s:
        events = list(s.scalars(select(AuditEvent).order_by(AuditEvent.id)))
        assert [(e.action, e.actor) for e in events] == [
            ("secret.create", "alice"),
            ("secret.decrypt", "worker"),
        ]
        assert events[1].detail["purpose"] == "clone acme/api"
        assert all(VALUE not in str(e.detail) for e in events)
        assert s.get(Secret, "a").last_used_by == "worker"


def test_ciphertext_swapped_between_rows_does_not_open(runtime):
    """The name is bound as associated data: row A's blobs under row B's name fail."""
    with runtime.session() as s:
        runtime.secrets.put(s, "a", "value-a", actor="x")
        runtime.secrets.put(s, "b", "value-b", actor="x")
    with runtime.session() as s:
        a, b = s.get(Secret, "a"), s.get(Secret, "b")
        b.ciphertext, b.nonce, b.wrapped_key, b.wrap_nonce = (
            a.ciphertext, a.nonce, a.wrapped_key, a.wrap_nonce,
        )
    with runtime.session() as s, pytest.raises(SecretError, match="integrity"):
        runtime.secrets.reveal(s, "b", actor="x", purpose="test")


def test_wrong_root_key_cannot_open(runtime):
    with runtime.session() as s:
        runtime.secrets.put(s, "a", VALUE, actor="x")
    other = SecretStore.from_config(generate_root_key())
    with runtime.session() as s, pytest.raises(SecretError, match="not configured"):
        other.reveal(s, "a", actor="x", purpose="test")


def test_rotation_rewraps_without_changing_values(runtime):
    old = runtime.config.secret_key
    with runtime.session() as s:
        runtime.secrets.put(s, "a", VALUE, actor="x")
    new = generate_root_key()
    rotated = SecretStore.from_config(new, previous=old)
    with runtime.session() as s:
        assert rotated.rotate(s, actor="admin") == 1
    only_new = SecretStore.from_config(new)
    with runtime.session() as s:
        assert only_new.reveal(s, "a", actor="x", purpose="t") == VALUE
        assert s.get(Secret, "a").key_id == RootKey.parse(new).key_id


def test_unavailable_without_root_key(runtime):
    store = SecretStore.from_config(None)
    assert not store.available
    with runtime.session() as s, pytest.raises(SecretError, match="GITLAS_SECRET_KEY"):
        store.put(s, "a", VALUE, actor="x")


@pytest.mark.parametrize("name", ["", "UPPER", "../etc", "-flag", "a" * 201])
def test_bad_names_refused(runtime, name):
    with runtime.session() as s, pytest.raises(SecretError):
        runtime.secrets.put(s, name, VALUE, actor="x")


def test_root_key_must_be_32_bytes():
    with pytest.raises(SecretError, match="32 bytes"):
        RootKey.parse("c2hvcnQ=")
    assert "key_id" in repr(RootKey.parse(generate_root_key()))
