"""Tests for signed audit checkpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization

from townlight_core.audit import (
    AuditActor,
    AuditHashChain,
    AuditSubject,
    CheckpointVerificationError,
    generate_keypair,
    make_checkpoint,
    private_key_from_pem,
    private_key_to_pem,
    public_key_from_pem,
    public_key_to_pem,
    sign_checkpoint,
    verify_checkpoint,
)

_CREATED_AT = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _actor() -> AuditActor:
    return AuditActor(actor_id="user-1", actor_type="staff")


def _subject() -> AuditSubject:
    return AuditSubject(subject_id="record-1", subject_type="records_request")


def _chain(length: int = 3) -> AuditHashChain:
    chain = AuditHashChain()
    for index in range(length):
        chain.record_event(
            actor=_actor(),
            action="updated",
            subject=_subject(),
            source_module="records",
            timestamp=_CREATED_AT + timedelta(minutes=index),
        )
    return chain


def test_checkpoint_round_trip_verifies() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(3)
    payload = make_checkpoint(chain, created_at=_CREATED_AT)

    signed = sign_checkpoint(payload, private_key)

    assert signed.payload["format"] == "townlight-audit-checkpoint/1"
    assert signed.payload["entry_count"] == 3
    assert signed.payload["head_hash"] == chain.events[-1].current_hash
    assert len(signed.key_id) == 16
    verify_checkpoint(signed, public_key)
    verify_checkpoint(signed, public_key, chain=chain)


def test_changed_payload_byte_fails_verification() -> None:
    private_key, public_key = generate_keypair()
    signed = sign_checkpoint(make_checkpoint(_chain(2), created_at=_CREATED_AT), private_key)

    tampered_payload = dict(signed.payload)
    tampered_payload["entry_count"] = 2 + 1
    tampered = signed.model_copy(update={"payload": tampered_payload})

    with pytest.raises(CheckpointVerificationError, match="signature"):
        verify_checkpoint(tampered, public_key)


def test_wrong_public_key_fails_verification() -> None:
    private_key, _ = generate_keypair()
    _, other_public_key = generate_keypair()
    signed = sign_checkpoint(make_checkpoint(_chain(2), created_at=_CREATED_AT), private_key)

    with pytest.raises(CheckpointVerificationError, match="key id"):
        verify_checkpoint(signed, other_public_key)


def test_chain_changed_after_checkpoint_fails_verification() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(3)
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    # Mutate an entry covered by the checkpoint; its hash no longer matches.
    chain.events[1] = chain.events[1].model_copy(update={"metadata": {"tampered": True}})

    with pytest.raises(CheckpointVerificationError, match="does not match checkpoint"):
        verify_checkpoint(signed, public_key, chain=chain)


def test_chain_with_more_entries_still_verifies_first_n() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(2)
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    chain.record_event(
        actor=_actor(),
        action="appended",
        subject=_subject(),
        source_module="records",
        timestamp=_CREATED_AT + timedelta(minutes=10),
    )

    verify_checkpoint(signed, public_key, chain=chain)


def test_chain_shorter_than_checkpoint_fails() -> None:
    private_key, public_key = generate_keypair()
    signed = sign_checkpoint(make_checkpoint(_chain(3), created_at=_CREATED_AT), private_key)

    with pytest.raises(CheckpointVerificationError, match="checkpoint covers"):
        verify_checkpoint(signed, public_key, chain=_chain(2))


def test_pem_round_trip_public_and_encrypted_private() -> None:
    private_key, public_key = generate_keypair()

    public_pem = public_key_to_pem(public_key)
    private_pem = private_key_to_pem(private_key, "correct horse battery staple")

    assert b"ENCRYPTED PRIVATE KEY" in private_pem

    loaded_public = public_key_from_pem(public_pem)
    loaded_private = private_key_from_pem(private_pem, "correct horse battery staple")

    signed = sign_checkpoint(make_checkpoint(_chain(1), created_at=_CREATED_AT), loaded_private)
    verify_checkpoint(signed, loaded_public)


def test_unencrypted_private_pem_is_refused() -> None:
    private_key, _ = generate_keypair()
    unencrypted = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )

    with pytest.raises(ValueError, match="must be encrypted"):
        private_key_from_pem(unencrypted, "irrelevant")


class _ScopedEvents(list):
    """A list of audit events carrying a chain scope, as a durable chain does."""

    def __init__(self, events: list, chain_id: str) -> None:
        super().__init__(events)
        self.chain_id = chain_id


def test_checkpoint_for_another_chain_id_fails_verification() -> None:
    private_key, public_key = generate_keypair()
    chain = _ScopedEvents(list(_chain(2).events), "chain-a")
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    other = _ScopedEvents(list(_chain(2).events), "chain-b")
    with pytest.raises(CheckpointVerificationError, match="chain"):
        verify_checkpoint(signed, public_key, chain=other)


def test_require_full_chain_rejects_prefix() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(2)
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    chain.record_event(
        actor=_actor(),
        action="appended",
        subject=_subject(),
        source_module="records",
        timestamp=_CREATED_AT + timedelta(minutes=10),
    )

    with pytest.raises(CheckpointVerificationError, match="full-chain"):
        verify_checkpoint(signed, public_key, chain=chain, require_full_chain=True)


def test_require_full_chain_accepts_full_chain() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(3)
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    verify_checkpoint(signed, public_key, chain=chain, require_full_chain=True)


def test_default_accepts_prefix_of_growing_chain() -> None:
    private_key, public_key = generate_keypair()
    chain = _chain(2)
    signed = sign_checkpoint(make_checkpoint(chain, created_at=_CREATED_AT), private_key)

    chain.record_event(
        actor=_actor(),
        action="appended",
        subject=_subject(),
        source_module="records",
        timestamp=_CREATED_AT + timedelta(minutes=10),
    )

    verify_checkpoint(signed, public_key, chain=chain, require_full_chain=False)


def test_naive_created_at_is_refused_by_make_checkpoint() -> None:
    naive = datetime(2026, 12, 3, 12, 0)
    with pytest.raises(ValueError, match="time zone"):
        make_checkpoint(_chain(1), created_at=naive)


def test_naive_created_at_is_refused_by_sign_checkpoint() -> None:
    private_key, _ = generate_keypair()
    payload = make_checkpoint(_chain(1), created_at=_CREATED_AT)
    payload["created_at"] = datetime(2026, 12, 3, 12, 0)

    with pytest.raises(ValueError, match="time zone"):
        sign_checkpoint(payload, private_key)


def test_naive_created_at_string_is_refused_by_sign_checkpoint() -> None:
    private_key, _ = generate_keypair()
    payload = make_checkpoint(_chain(1), created_at=_CREATED_AT)
    payload["created_at"] = "2026-12-03T12:00:00"

    with pytest.raises(ValueError, match="time zone"):
        sign_checkpoint(payload, private_key)


def test_private_key_to_pem_requires_password() -> None:
    private_key, _ = generate_keypair()

    with pytest.raises(ValueError, match="password"):
        private_key_to_pem(private_key, "")
