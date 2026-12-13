"""Database-free tests for the durable handoff store's contract helpers.

The PostgreSQL behavior (idempotent enqueue, receipts, triggers, concurrency) lives in
``test_handoff_postgres.py``. These tests prove the validation, canonical hashing and bind
checks that run before any database call.
"""

from __future__ import annotations

import uuid

import pytest

from townlight_core.handoff import (
    Conflict,
    HandoffError,
    HandoffStore,
    InvalidInput,
    NotFound,
    canonical_json,
    canonical_sha256,
)
from townlight_core.handoff.repository import (
    _build_enqueue_row,
    _handoff_uuid,
    _receipt_digest,
)


def _enqueue_values(**overrides):
    values = {
        "source_id": "story-1",
        "source_revision": 3,
        "approval_ref": "approval-1",
        "correlation_id": "corr-1",
        "idempotency_key": "send-once",
        "payload": {"title": "Road work", "body": "Crews start Monday"},
    }
    values.update(overrides)
    return values


def test_canonical_json_is_sorted_and_compact() -> None:
    first = canonical_json({"b": 2, "a": 1})
    second = canonical_json({"a": 1, "b": 2})

    assert first == second == '{"a":1,"b":2}'


def test_canonical_sha256_ignores_key_order() -> None:
    assert canonical_sha256({"a": 1, "b": 2}) == canonical_sha256({"b": 2, "a": 1})
    assert canonical_sha256({"a": 1}) != canonical_sha256({"a": 2})


def test_build_enqueue_row_records_a_pending_handoff_with_its_payload_hash() -> None:
    row = _build_enqueue_row("utilities", **_enqueue_values())

    assert row["scope_id"] == "utilities"
    assert isinstance(row["handoff_id"], uuid.UUID)
    assert row["source_id"] == "story-1"
    assert row["source_revision"] == 3
    assert row["approval_ref"] == "approval-1"
    assert row["correlation_id"] == "corr-1"
    assert row["idempotency_key"] == "send-once"
    assert row["status"] == "pending"
    assert row["payload_sha256"] == canonical_sha256(_enqueue_values()["payload"])


def test_each_enqueue_gets_its_own_handoff_id() -> None:
    first = _build_enqueue_row("utilities", **_enqueue_values())
    second = _build_enqueue_row("utilities", **_enqueue_values())

    assert first["handoff_id"] != second["handoff_id"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_id", ""),
        ("source_id", "   "),
        ("approval_ref", ""),
        ("correlation_id", ""),
        ("idempotency_key", ""),
        ("source_id", 7),
        ("idempotency_key", "x" * 201),
        ("payload", ["not", "an", "object"]),
    ],
)
def test_enqueue_validation_refuses_bad_values(field: str, value: object) -> None:
    with pytest.raises(InvalidInput):
        _build_enqueue_row("utilities", **_enqueue_values(**{field: value}))


@pytest.mark.parametrize("revision", [0, -1, 1.5, True, "3", None])
def test_enqueue_validation_refuses_non_positive_revisions(revision: object) -> None:
    with pytest.raises(InvalidInput):
        _build_enqueue_row("utilities", **_enqueue_values(source_revision=revision))


@pytest.mark.parametrize("scope_id", ["", "   ", 5, "s" * 65])
def test_enqueue_validation_refuses_bad_scopes(scope_id: object) -> None:
    with pytest.raises(InvalidInput):
        _build_enqueue_row(scope_id, **_enqueue_values())


def test_receipt_digest_is_stable_and_receipt_sensitive() -> None:
    assert _receipt_digest({"status": "sent", "id": 1}) == _receipt_digest(
        {"id": 1, "status": "sent"}
    )
    assert _receipt_digest({"status": "sent", "id": 1}) != _receipt_digest(
        {"status": "sent", "id": 2}
    )


def test_handoff_uuid_accepts_uuid_and_string() -> None:
    value = uuid.uuid4()
    assert _handoff_uuid(value) is value
    assert _handoff_uuid(str(value)) == value


def test_handoff_uuid_refuses_a_non_uuid() -> None:
    with pytest.raises(InvalidInput, match="UUID"):
        _handoff_uuid("not-a-uuid")


def test_store_refuses_a_bind_that_is_not_an_engine_or_connection() -> None:
    with pytest.raises(TypeError, match="Engine or Connection"):
        HandoffStore(object())  # type: ignore[arg-type]


def test_error_types_are_distinct_contract_violations() -> None:
    assert issubclass(Conflict, HandoffError)
    assert issubclass(InvalidInput, HandoffError)
    assert issubclass(NotFound, LookupError)
    assert not issubclass(NotFound, HandoffError)
