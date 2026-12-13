"""Townlight Core hash-chained audit primitives."""

from __future__ import annotations

from .checkpoint import (
    CHECKPOINT_FORMAT,
    CheckpointVerificationError,
    SignedCheckpoint,
    generate_keypair,
    make_checkpoint,
    private_key_from_pem,
    private_key_to_pem,
    public_key_from_pem,
    public_key_to_pem,
    sign_checkpoint,
    verify_checkpoint,
)
from .primitives import (
    ZERO_HASH,
    AuditActor,
    AuditEvent,
    AuditHashChain,
    AuditSubject,
    PersistedAuditLogEntry,
    canonical_audit_actor_id,
    canonical_audit_details,
    canonical_audit_timestamp,
    compute_persisted_audit_hash,
    record_event,
    verify_chain,
    verify_persisted_audit_chain,
)

__all__ = [
    "CHECKPOINT_FORMAT",
    "ZERO_HASH",
    "AuditActor",
    "AuditEvent",
    "AuditHashChain",
    "AuditSubject",
    "CheckpointVerificationError",
    "PersistedAuditLogEntry",
    "SignedCheckpoint",
    "canonical_audit_actor_id",
    "canonical_audit_details",
    "canonical_audit_timestamp",
    "compute_persisted_audit_hash",
    "generate_keypair",
    "make_checkpoint",
    "private_key_from_pem",
    "private_key_to_pem",
    "public_key_from_pem",
    "public_key_to_pem",
    "record_event",
    "sign_checkpoint",
    "verify_chain",
    "verify_checkpoint",
    "verify_persisted_audit_chain",
]
