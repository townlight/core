"""Signed audit checkpoints for Townlight Core.

A checkpoint states that, at a given time, a hash chain contained ``N``
entries and ended in a particular head hash. Signing the checkpoint with an
Ed25519 key lets anyone holding the matching public key confirm that the
statement was made by the key holder and that it still matches the chain.

The checkpoint payload is serialized with the same canonical JSON used by
:mod:`townlight_core.audit.primitives`, so signatures are deterministic across
processes and platforms. ``format`` is stored inside the signed payload so the
algorithm can change without ambiguity.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, Field

from .primitives import (
    ZERO_HASH,
    AuditEvent,
    AuditHashChain,
    _canonical_json,
    _canonicalize,
    _require_timezone,
    verify_chain,
)

CHECKPOINT_FORMAT = "townlight-audit-checkpoint/1"


class CheckpointVerificationError(ValueError):
    """Raised when a signed audit checkpoint does not verify."""


class SignedCheckpoint(BaseModel):
    """A checkpoint payload together with its signer key id and signature."""

    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any]
    key_id: str = Field(min_length=16, max_length=16)
    signature: str


def _chain_events(chain: AuditHashChain | list[AuditEvent] | tuple[AuditEvent, ...]) -> list[AuditEvent]:
    if isinstance(chain, AuditHashChain):
        return list(chain.events)
    return list(chain)


def _chain_scope(chain: AuditHashChain | list[AuditEvent] | tuple[AuditEvent, ...]) -> str | None:
    for attribute in ("chain_id", "scope"):
        value = getattr(chain, attribute, None)
        if value is not None:
            return str(value)
    return None


def _require_payload_time_zone(value: Any) -> None:
    """Refuse a checkpoint ``created_at`` that has no time zone.

    ``make_checkpoint`` stores ``created_at`` as an ISO 8601 string, so both a
    ``datetime`` and a string payload value are accepted here; the string is
    parsed only to check its offset and the payload bytes are never rewritten.
    """

    message = "checkpoint created_at must include a time zone (e.g. tzinfo=UTC)"
    if isinstance(value, datetime):
        try:
            _require_timezone(value)
        except ValueError as exc:
            raise ValueError(message) from exc
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                "checkpoint created_at must be an ISO 8601 timestamp"
            ) from exc
        try:
            _require_timezone(parsed)
        except ValueError as exc:
            raise ValueError(message) from exc


def _key_id_for_public_key(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return hashlib.sha256(raw).hexdigest()[:16]


def make_checkpoint(
    chain: AuditHashChain | list[AuditEvent] | tuple[AuditEvent, ...],
    *,
    created_at: datetime,
) -> dict[str, Any]:
    """Build the unsigned checkpoint payload for ``chain``."""

    try:
        _require_timezone(created_at)
    except ValueError as exc:
        raise ValueError(
            "checkpoint created_at must include a time zone (e.g. tzinfo=UTC)"
        ) from exc
    events = _chain_events(chain)
    head_hash = events[-1].current_hash if events else ZERO_HASH
    return {
        "format": CHECKPOINT_FORMAT,
        "chain_id": _chain_scope(chain),
        "entry_count": len(events),
        "head_hash": head_hash,
        "created_at": _canonicalize(created_at.astimezone(UTC)),
    }


def sign_checkpoint(
    payload: dict[str, Any],
    private_key: Ed25519PrivateKey,
) -> SignedCheckpoint:
    """Sign ``payload`` with ``private_key`` and return a signed checkpoint."""

    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("private_key must be an Ed25519PrivateKey")
    if "format" not in payload:
        raise ValueError("checkpoint payload must include a 'format' field")
    _require_payload_time_zone(payload.get("created_at"))
    message = _canonical_json(payload).encode("utf-8")
    signature = private_key.sign(message)
    return SignedCheckpoint(
        payload=payload,
        key_id=_key_id_for_public_key(private_key.public_key()),
        signature=base64.b64encode(signature).decode("ascii"),
    )


def verify_checkpoint(
    signed: SignedCheckpoint,
    public_key: Ed25519PublicKey,
    chain: AuditHashChain | list[AuditEvent] | tuple[AuditEvent, ...] | None = None,
    *,
    require_full_chain: bool = False,
) -> None:
    """Verify a signed checkpoint or raise :class:`CheckpointVerificationError`."""

    if not isinstance(public_key, Ed25519PublicKey):
        raise TypeError("public_key must be an Ed25519PublicKey")

    expected_key_id = _key_id_for_public_key(public_key)
    if signed.key_id != expected_key_id:
        raise CheckpointVerificationError(
            f"checkpoint key id {signed.key_id!r} does not match public key "
            f"id {expected_key_id!r}"
        )

    if signed.payload.get("format") != CHECKPOINT_FORMAT:
        raise CheckpointVerificationError(
            f"unsupported checkpoint format {signed.payload.get('format')!r}"
        )

    try:
        signature = base64.b64decode(signed.signature, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CheckpointVerificationError("checkpoint signature is not valid base64") from exc

    try:
        public_key.verify(
            signature,
            _canonical_json(signed.payload).encode("utf-8"),
        )
    except InvalidSignature as exc:
        raise CheckpointVerificationError(
            "checkpoint signature does not match its payload or public key"
        ) from exc

    if chain is None:
        return

    events = _chain_events(chain)

    payload_chain_id = signed.payload.get("chain_id")
    chain_scope = _chain_scope(chain)
    if (
        payload_chain_id is not None
        and chain_scope is not None
        and str(payload_chain_id) != chain_scope
    ):
        raise CheckpointVerificationError(
                f"checkpoint is for chain {payload_chain_id!r}, "
                f"not {chain_scope!r}"
            )

    entry_count = signed.payload.get("entry_count")
    head_hash = signed.payload.get("head_hash")
    if not isinstance(entry_count, int) or entry_count < 0:
        raise CheckpointVerificationError("checkpoint entry_count is not a non-negative integer")
    if entry_count > len(events):
        raise CheckpointVerificationError(
            f"chain has {len(events)} entries but checkpoint covers {entry_count}"
        )
    if require_full_chain and entry_count != len(events):
        raise CheckpointVerificationError(
            f"checkpoint covers {entry_count} of {len(events)} entries; "
            "a full-chain checkpoint is required"
        )

    covered = events[:entry_count]
    if not verify_chain(covered):
        raise CheckpointVerificationError(
            "chain does not match checkpoint: first entries are not an intact hash chain"
        )

    actual_head = covered[-1].current_hash if covered else ZERO_HASH
    if actual_head != head_hash:
        raise CheckpointVerificationError(
            f"chain does not match checkpoint: head hash {actual_head!r} "
            f"!= checkpoint {head_hash!r}"
        )


def generate_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    """Return a fresh Ed25519 private/public key pair."""

    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def public_key_to_pem(public_key: Ed25519PublicKey) -> str:
    """Serialize ``public_key`` as an unencrypted SubjectPublicKeyInfo PEM."""

    return public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def public_key_from_pem(data: str | bytes) -> Ed25519PublicKey:
    """Load an Ed25519 public key from PEM text."""

    raw = data.encode("ascii") if isinstance(data, str) else data
    public_key = serialization.load_pem_public_key(raw)
    if not isinstance(public_key, Ed25519PublicKey):
        raise TypeError("PEM does not contain an Ed25519 public key")
    return public_key


def private_key_to_pem(private_key: Ed25519PrivateKey, password: str) -> bytes:
    """Serialize ``private_key`` as an encrypted PKCS#8 PEM.

    An unencrypted private key is never produced; ``password`` is required.
    """

    if not password:
        raise ValueError("a non-empty password is required for encrypted PEM output")
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(password.encode("utf-8")),
    )


def private_key_from_pem(data: str | bytes, password: str) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from an encrypted PEM; refuse plaintext PEM."""

    raw = data.encode("ascii") if isinstance(data, str) else data
    if b"ENCRYPTED PRIVATE KEY" not in raw:
        raise ValueError("private key PEM must be encrypted; unencrypted PEM is refused")
    if not password:
        raise ValueError("a non-empty password is required to load an encrypted PEM")
    private_key = serialization.load_pem_private_key(raw, password=password.encode("utf-8"))
    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("PEM does not contain an Ed25519 private key")
    return private_key


__all__ = [
    "CHECKPOINT_FORMAT",
    "CheckpointVerificationError",
    "SignedCheckpoint",
    "generate_keypair",
    "make_checkpoint",
    "private_key_from_pem",
    "private_key_to_pem",
    "public_key_from_pem",
    "public_key_to_pem",
    "sign_checkpoint",
    "verify_checkpoint",
]
