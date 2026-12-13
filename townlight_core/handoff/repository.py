# SPDX-License-Identifier: Apache-2.0
"""Transaction-owned store for durable handoffs and delivery receipts.

A product records an approved item to send (source, exact revision, approval, correlation id
and an idempotency key) before it hands delivery to another system. Delivery writes a receipt.
An exact retry with the same idempotency key returns the first result and never records or
sends the work twice.

Every write issued by one store call runs in one transaction. When the caller passes an
``Engine`` the store opens ``engine.begin()`` for that call. When the caller passes a
``Connection`` the write joins the caller's transaction and the caller owns commit/rollback.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from townlight_core.handoff.errors import Conflict, InvalidInput, NotFound

MAX_SCOPE_ID = 64
MAX_SOURCE_ID = 200
MAX_APPROVAL_REF = 200
MAX_CORRELATION_ID = 200
MAX_IDEMPOTENCY_KEY = 200

STATUS_PENDING = "pending"
STATUS_DELIVERED = "delivered"
STATUS_FAILED = "failed"
STATUSES = (STATUS_PENDING, STATUS_DELIVERED, STATUS_FAILED)


def canonical_json(value: dict[str, Any]) -> str:
    """Return the canonical JSON text used for hashing and storage."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_sha256(value: dict[str, Any]) -> str:
    """Return the SHA-256 hex digest of a document's canonical JSON."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _required_text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{field} must be a string")
    if not value.strip():
        raise InvalidInput(f"{field} must not be blank")
    if len(value) > maximum:
        raise InvalidInput(f"{field} is too long")
    return value


def _json_document(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidInput(f"{field} must be a JSON object")
    try:
        canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise InvalidInput(f"{field} is not JSON-serializable") from exc
    return value


def _positive_revision(value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InvalidInput("source_revision must be a positive integer")
    return value


def _handoff_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise InvalidInput("handoff_id must be a UUID") from exc


def _build_enqueue_row(
    scope_id: Any,
    *,
    source_id: Any,
    source_revision: Any,
    approval_ref: Any,
    correlation_id: Any,
    idempotency_key: Any,
    payload: Any,
) -> dict[str, Any]:
    """Validate one enqueue request and return the row values, without touching a database."""
    scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
    source_id = _required_text(source_id, "source_id", MAX_SOURCE_ID)
    approval_ref = _required_text(approval_ref, "approval_ref", MAX_APPROVAL_REF)
    correlation_id = _required_text(correlation_id, "correlation_id", MAX_CORRELATION_ID)
    idempotency_key = _required_text(idempotency_key, "idempotency_key", MAX_IDEMPOTENCY_KEY)
    source_revision = _positive_revision(source_revision)
    payload = _json_document(payload, "payload")
    return {
        "scope_id": scope_id,
        "handoff_id": uuid.uuid4(),
        "source_id": source_id,
        "source_revision": source_revision,
        "approval_ref": approval_ref,
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
        "payload": payload,
        "payload_sha256": canonical_sha256(payload),
        "status": STATUS_PENDING,
    }


def _receipt_digest(receipt: dict[str, Any]) -> str:
    """Return the hash that identifies one receipt document."""
    return canonical_sha256(receipt)


def _handoff_row(row: Any) -> dict[str, Any]:
    return {
        "scope_id": row.scope_id,
        "handoff_id": str(row.handoff_id),
        "source_id": row.source_id,
        "source_revision": row.source_revision,
        "approval_ref": row.approval_ref,
        "correlation_id": row.correlation_id,
        "idempotency_key": row.idempotency_key,
        "payload": row.payload_json,
        "payload_sha256": row.payload_sha256,
        "status": row.status,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _receipt_row(row: Any) -> dict[str, Any]:
    return {
        "scope_id": row.scope_id,
        "handoff_id": str(row.handoff_id),
        "receipt": row.receipt_json,
        "receipt_sha256": row.receipt_sha256,
        "delivered_at": row.delivered_at,
    }


_HANDOFF_COLUMNS = (
    "scope_id, handoff_id, source_id, source_revision, approval_ref, correlation_id, "
    "idempotency_key, payload_json, payload_sha256, status, created_at, updated_at"
)


class HandoffStore:
    """Record durable handoffs and their delivery receipts for one or more scopes."""

    def __init__(self, bind: Engine | Connection) -> None:
        if not isinstance(bind, (Engine, Connection)):
            raise TypeError("bind must be a SQLAlchemy Engine or Connection")
        self._bind = bind

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        if isinstance(self._bind, Engine):
            with self._bind.begin() as connection:
                yield connection
        else:
            yield self._bind

    def enqueue(
        self,
        scope_id: str,
        *,
        source_id: str,
        source_revision: int,
        approval_ref: str,
        correlation_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Record one approved item to send and return the durable handoff.

        The same ``idempotency_key`` with the same payload returns the existing row and records
        nothing new. The same key with a different payload raises ``Conflict``. Re-enqueueing a
        failed handoff with the same payload moves it back to ``pending`` for a retry.
        """
        values = _build_enqueue_row(
            scope_id,
            source_id=source_id,
            source_revision=source_revision,
            approval_ref=approval_ref,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            payload=payload,
        )
        with self._transaction() as connection:
            for _ in range(2):
                inserted = connection.execute(
                    text(
                        "INSERT INTO townlight_core_handoffs "
                        "(scope_id, handoff_id, source_id, source_revision, approval_ref, "
                        "correlation_id, idempotency_key, payload_json, payload_sha256, status) "
                        "VALUES (:scope_id, :handoff_id, :source_id, :source_revision, "
                        ":approval_ref, :correlation_id, :idempotency_key, "
                        "CAST(:payload AS jsonb), :payload_sha256, :status) "
                        "ON CONFLICT (scope_id, idempotency_key) DO NOTHING "
                        "RETURNING handoff_id"
                    ),
                    {
                        "scope_id": values["scope_id"],
                        "handoff_id": values["handoff_id"],
                        "source_id": values["source_id"],
                        "source_revision": values["source_revision"],
                        "approval_ref": values["approval_ref"],
                        "correlation_id": values["correlation_id"],
                        "idempotency_key": values["idempotency_key"],
                        "payload": canonical_json(values["payload"]),
                        "payload_sha256": values["payload_sha256"],
                        "status": values["status"],
                    },
                ).scalar_one_or_none()
                if inserted is not None:
                    row = (
                        connection.execute(
                            text(
                                f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                                "WHERE handoff_id = :handoff_id"
                            ),
                            {"handoff_id": inserted},
                        )
                        .mappings()
                        .one()
                    )
                    return _handoff_row(row)

                existing = (
                    connection.execute(
                        text(
                            f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                            "WHERE scope_id = :scope_id AND idempotency_key = :idempotency_key "
                            "FOR UPDATE"
                        ),
                        {
                            "scope_id": values["scope_id"],
                            "idempotency_key": values["idempotency_key"],
                        },
                    )
                    .mappings()
                    .first()
                )
                if existing is None:
                    # The conflicting writer rolled back; try the insert once more.
                    continue
                if existing["payload_sha256"] != values["payload_sha256"]:
                    raise Conflict(
                        f"idempotency key {values['idempotency_key']!r} in scope "
                        f"{values['scope_id']!r} is already used for a different payload"
                    )
                result = _handoff_row(existing)
                if result["status"] == STATUS_FAILED:
                    updated_at = connection.execute(
                        text(
                            "UPDATE townlight_core_handoffs "
                            "SET status = :pending, updated_at = now() "
                            "WHERE handoff_id = :handoff_id AND status = :failed "
                            "RETURNING updated_at"
                        ),
                        {
                            "pending": STATUS_PENDING,
                            "failed": STATUS_FAILED,
                            "handoff_id": existing["handoff_id"],
                        },
                    ).scalar_one_or_none()
                    if updated_at is not None:
                        result["status"] = STATUS_PENDING
                        result["updated_at"] = updated_at
                return result
        raise Conflict(
            f"could not enqueue handoff for idempotency key "
            f"{values['idempotency_key']!r} in scope {values['scope_id']!r}"
        )

    def mark_delivered(self, handoff_id: Any, receipt: dict[str, Any]) -> dict[str, Any]:
        """Record delivery of one handoff and return its durable receipt.

        The first receipt wins. A later call with the same receipt returns that first receipt
        unchanged; a different receipt raises ``Conflict``.
        """
        handoff_id = _handoff_uuid(handoff_id)
        receipt = _json_document(receipt, "receipt")
        digest = _receipt_digest(receipt)

        with self._transaction() as connection:
            handoff = (
                connection.execute(
                    text(
                        f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                        "WHERE handoff_id = :handoff_id FOR UPDATE"
                    ),
                    {"handoff_id": handoff_id},
                )
                .mappings()
                .first()
            )
            if handoff is None:
                raise NotFound(f"handoff {handoff_id} does not exist")

            existing = (
                connection.execute(
                    text(
                        "SELECT scope_id, handoff_id, receipt_json, receipt_sha256, delivered_at "
                        "FROM townlight_core_handoff_receipts "
                        "WHERE scope_id = :scope_id AND handoff_id = :handoff_id"
                    ),
                    {"scope_id": handoff["scope_id"], "handoff_id": handoff_id},
                )
                .mappings()
                .first()
            )
            if existing is not None:
                if existing["receipt_sha256"] != digest:
                    raise Conflict(
                        f"handoff {handoff_id} already has a different delivery receipt"
                    )
                return _receipt_row(existing)

            if handoff["status"] == STATUS_DELIVERED:
                raise Conflict(f"handoff {handoff_id} is delivered but has no receipt")
            if handoff["status"] != STATUS_PENDING:
                raise Conflict(
                    f"handoff {handoff_id} is {handoff['status']}, not pending; "
                    "retry it before delivering"
                )

            delivered_at = connection.execute(
                text(
                    "INSERT INTO townlight_core_handoff_receipts "
                    "(scope_id, handoff_id, receipt_json, receipt_sha256) "
                    "VALUES (:scope_id, :handoff_id, CAST(:receipt AS jsonb), :receipt_sha256) "
                    "RETURNING delivered_at"
                ),
                {
                    "scope_id": handoff["scope_id"],
                    "handoff_id": handoff_id,
                    "receipt": canonical_json(receipt),
                    "receipt_sha256": digest,
                },
            ).scalar_one()
            connection.execute(
                text(
                    "UPDATE townlight_core_handoffs "
                    "SET status = :delivered, updated_at = now() "
                    "WHERE handoff_id = :handoff_id AND status = :pending"
                ),
                {
                    "delivered": STATUS_DELIVERED,
                    "pending": STATUS_PENDING,
                    "handoff_id": handoff_id,
                },
            )
        return {
            "scope_id": handoff["scope_id"],
            "handoff_id": str(handoff_id),
            "receipt": receipt,
            "receipt_sha256": digest,
            "delivered_at": delivered_at,
        }

    def mark_failed(self, handoff_id: Any) -> dict[str, Any]:
        """Move a pending handoff to ``failed`` so it can be retried later."""
        handoff_id = _handoff_uuid(handoff_id)
        with self._transaction() as connection:
            handoff = (
                connection.execute(
                    text(
                        f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                        "WHERE handoff_id = :handoff_id FOR UPDATE"
                    ),
                    {"handoff_id": handoff_id},
                )
                .mappings()
                .first()
            )
            if handoff is None:
                raise NotFound(f"handoff {handoff_id} does not exist")
            if handoff["status"] == STATUS_FAILED:
                return _handoff_row(handoff)
            if handoff["status"] == STATUS_DELIVERED:
                raise Conflict(f"handoff {handoff_id} is already delivered")
            updated = (
                connection.execute(
                    text(
                        f"UPDATE townlight_core_handoffs SET status = :failed, updated_at = now() "
                        f"WHERE handoff_id = :handoff_id AND status = :pending "
                        f"RETURNING {_HANDOFF_COLUMNS}"
                    ),
                    {
                        "failed": STATUS_FAILED,
                        "pending": STATUS_PENDING,
                        "handoff_id": handoff_id,
                    },
                )
                .mappings()
                .one()
            )
        return _handoff_row(updated)

    def pending(self, scope_id: str) -> list[dict[str, Any]]:
        """Return every pending handoff in one scope, oldest first."""
        scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        with self._transaction() as connection:
            rows = (
                connection.execute(
                    text(
                        f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                        "WHERE scope_id = :scope_id AND status = :pending "
                        "ORDER BY created_at ASC, handoff_id ASC"
                    ),
                    {"scope_id": scope_id, "pending": STATUS_PENDING},
                )
                .mappings()
                .all()
            )
        return [_handoff_row(row) for row in rows]

    def get(self, handoff_id: Any, *, scope_id: str | None = None) -> dict[str, Any]:
        """Return one handoff with its receipt if it has been delivered."""
        handoff_id = _handoff_uuid(handoff_id)
        if scope_id is not None:
            scope_id = _required_text(scope_id, "scope_id", MAX_SCOPE_ID)
        with self._transaction() as connection:
            sql = (
                f"SELECT {_HANDOFF_COLUMNS} FROM townlight_core_handoffs "
                "WHERE handoff_id = :handoff_id"
            )
            params: dict[str, Any] = {"handoff_id": handoff_id}
            if scope_id is not None:
                sql += " AND scope_id = :scope_id"
                params["scope_id"] = scope_id
            row = connection.execute(text(sql), params).mappings().first()
            if row is None:
                raise NotFound(f"handoff {handoff_id} does not exist")
            receipt = (
                connection.execute(
                    text(
                        "SELECT scope_id, handoff_id, receipt_json, receipt_sha256, delivered_at "
                        "FROM townlight_core_handoff_receipts "
                        "WHERE scope_id = :scope_id AND handoff_id = :handoff_id"
                    ),
                    {"scope_id": row["scope_id"], "handoff_id": handoff_id},
                )
                .mappings()
                .first()
            )
        result = _handoff_row(row)
        result["receipt"] = _receipt_row(receipt) if receipt is not None else None
        return result


__all__ = [
    "HandoffStore",
    "canonical_json",
    "canonical_sha256",
]
