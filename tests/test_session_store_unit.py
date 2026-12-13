"""Database-free tests for the durable staff-session store's contract.

The PostgreSQL behavior (restart survival, shared workers, revocation, expiry, 1,000 grants,
proof-never-stored) lives in ``test_session_store_postgres.py``. These tests prove the digest
and grant validation and that every store call opens exactly one transaction.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from townlight_core.auth.session_store import (
    StaffSessionGrant,
    StaffSessionGrantError,
    StaffSessionStore,
    session_digest,
)


def _grant(**overrides) -> StaffSessionGrant:
    values = {
        "digest": "a" * 64,
        "account_id": "clerk@example.gov",
        "role": "clerk",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    values.update(overrides)
    return StaffSessionGrant(**values)


class _Result:
    def __init__(self, row=None, rowcount=0) -> None:
        self._row = row
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self._row


class _Connection:
    def __init__(self, result: _Result) -> None:
        self.result = result
        self.calls: list[tuple[object, object]] = []

    def execute(self, statement, parameters):
        self.calls.append((statement, parameters))
        return self.result


class _Begin:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def __enter__(self) -> _Connection:
        return self.connection

    def __exit__(self, *exc_info) -> None:
        return None


class _Engine:
    def __init__(self, result: _Result | None = None) -> None:
        self.connection = _Connection(result or _Result())
        self.begin_count = 0

    def begin(self) -> _Begin:
        self.begin_count += 1
        return _Begin(self.connection)


def test_session_digest_is_sha256_hex_and_hides_the_proof() -> None:
    proof = "proof-that-must-never-be-stored"

    digest = session_digest(proof)

    assert digest == hashlib.sha256(proof.encode("utf-8")).hexdigest()
    assert len(digest) == 64
    assert digest != proof
    assert session_digest(proof) == digest


@pytest.mark.parametrize("proof", ["", None, 123])
def test_session_digest_rejects_non_string_or_empty(proof) -> None:
    with pytest.raises(StaffSessionGrantError):
        session_digest(proof)


def test_grant_normalizes_and_defaults_created_at_to_none() -> None:
    grant = _grant(account_id="  clerk@example.gov  ", role="  clerk  ")

    assert grant.account_id == "clerk@example.gov"
    assert grant.role == "clerk"
    assert grant.created_at is None
    assert grant.expires_at.tzinfo is not None


@pytest.mark.parametrize(
    "overrides",
    [
        {"digest": "not-a-digest"},
        {"digest": "A" * 64},
        {"account_id": "   "},
        {"role": ""},
        {"expires_at": "2026-12-03"},
        {"created_at": "2026-12-03"},
    ],
)
def test_grant_rejects_invalid_values(overrides) -> None:
    with pytest.raises(StaffSessionGrantError):
        _grant(**overrides)


def test_put_opens_one_transaction_and_sends_only_the_digest() -> None:
    engine = _Engine()
    store = StaffSessionStore(engine)
    grant = _grant()

    store.put(grant)

    assert engine.begin_count == 1
    statement, parameters = engine.connection.calls[0]
    assert "townlight_core_staff_sessions" in str(statement)
    assert parameters["digest"] == grant.digest


def test_get_opens_one_transaction_and_maps_a_row() -> None:
    now = datetime.now(UTC)
    row = {
        "digest": "b" * 64,
        "account_id": "clerk@example.gov",
        "role": "clerk",
        "created_at": now,
        "expires_at": now + timedelta(hours=1),
    }
    engine = _Engine(_Result(row))
    store = StaffSessionStore(engine)

    grant = store.get("b" * 64, now)

    assert engine.begin_count == 1
    assert grant is not None and grant.account_id == "clerk@example.gov"


def test_get_returns_none_when_no_active_row() -> None:
    engine = _Engine(_Result(None))
    store = StaffSessionStore(engine)

    assert store.get("c" * 64, datetime.now(UTC)) is None
    assert engine.begin_count == 1


def test_revoke_account_and_purge_open_one_transaction_each() -> None:
    engine = _Engine(_Result(rowcount=3))
    store = StaffSessionStore(engine)

    assert store.revoke_account("clerk@example.gov", "admin@example.gov") == 3
    assert store.purge_expired(datetime.now(UTC)) == 3
    assert engine.begin_count == 2


def test_revoke_reports_whether_an_active_grant_matched() -> None:
    matching = _Engine(_Result(rowcount=1))
    missing = _Engine(_Result(rowcount=0))

    assert StaffSessionStore(matching).revoke("d" * 64, "admin@example.gov") is True
    assert StaffSessionStore(missing).revoke("d" * 64, "admin@example.gov") is False
    assert matching.begin_count == 1 and missing.begin_count == 1
