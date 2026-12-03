"""PostgreSQL-backed tests for the durable shared staff-session store.

These tests need a disposable real PostgreSQL. Point
``TOWNLIGHT_CORE_SESSION_TEST_PG_URL`` at an empty database the test may upgrade
and truncate. Without it the module skips with a clear reason (no Docker here).
The database-free contract proof lives in ``test_session_store_unit.py``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from townlight_core.auth.session_store import (
    StaffSessionGrant,
    StaffSessionStore,
    session_digest,
)
from townlight_core.migrations.runner import upgrade_to_head

PG_URL = os.environ.get("TOWNLIGHT_CORE_SESSION_TEST_PG_URL")

pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason=(
        "TOWNLIGHT_CORE_SESSION_TEST_PG_URL is not set; these tests need a disposable "
        "PostgreSQL database (no Docker here)"
    ),
)

TABLE = "townlight_core_staff_sessions"


def _grant(index: int = 0, **overrides) -> StaffSessionGrant:
    values = {
        "digest": session_digest(f"proof-{index}"),
        "account_id": f"clerk{index}@example.gov",
        "role": "clerk",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    values.update(overrides)
    return StaffSessionGrant(**values)


@pytest.fixture(scope="session")
def engine():
    old_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = PG_URL
    try:
        upgrade_to_head()
    finally:
        if old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old_url
    created = sa.create_engine(PG_URL, future=True)
    try:
        yield created
    finally:
        created.dispose()


@pytest.fixture
def store(engine):
    with engine.begin() as connection:
        connection.execute(sa.text(f"TRUNCATE {TABLE}"))
    return StaffSessionStore(engine)


def test_grant_survives_a_new_engine(engine, store) -> None:
    grant = _grant(1)
    store.put(grant)

    restarted = sa.create_engine(PG_URL, future=True)
    try:
        found = StaffSessionStore(restarted).get(grant.digest, datetime.now(UTC))
    finally:
        restarted.dispose()

    assert found is not None
    assert found.account_id == grant.account_id
    assert found.role == grant.role


def test_two_engines_see_the_same_grant(engine, store) -> None:
    grant = _grant(2)
    store.put(grant)

    other = sa.create_engine(PG_URL, future=True)
    try:
        assert StaffSessionStore(other).get(grant.digest, datetime.now(UTC)) is not None
    finally:
        other.dispose()


def test_revoke_from_the_other_engine_hides_the_grant(engine, store) -> None:
    grant = _grant(3)
    store.put(grant)

    other = sa.create_engine(PG_URL, future=True)
    try:
        assert StaffSessionStore(other).revoke(grant.digest, "admin@example.gov") is True
        assert StaffSessionStore(other).revoke(grant.digest, "admin@example.gov") is False
    finally:
        other.dispose()

    assert store.get(grant.digest, datetime.now(UTC)) is None


def test_revoke_account_revokes_every_active_grant(store) -> None:
    first = _grant(4, account_id="same@example.gov")
    second = _grant(5, account_id="same@example.gov")
    other = _grant(6, account_id="other@example.gov")
    for grant in (first, second, other):
        store.put(grant)

    assert store.revoke_account("same@example.gov", "admin@example.gov") == 2
    now = datetime.now(UTC)
    assert store.get(first.digest, now) is None
    assert store.get(second.digest, now) is None
    assert store.get(other.digest, now) is not None


def test_expired_grants_are_not_returned(store) -> None:
    past = datetime.now(UTC) - timedelta(minutes=1)
    expired = _grant(7, expires_at=past)
    store.put(expired)

    assert store.get(expired.digest, datetime.now(UTC)) is None


def test_purge_expired_deletes_only_expired_grants(engine, store) -> None:
    past = datetime.now(UTC) - timedelta(minutes=1)
    expired = _grant(8, expires_at=past)
    active = _grant(9)
    store.put(expired)
    store.put(active)

    assert store.purge_expired(datetime.now(UTC)) == 1
    assert store.get(active.digest, datetime.now(UTC)) is not None


def test_one_thousand_grants_are_stored_and_one_is_read_back(engine, store) -> None:
    grants = [_grant(index) for index in range(1000)]
    for grant in grants:
        store.put(grant)

    with engine.connect() as connection:
        count = connection.execute(sa.text(f"SELECT count(*) FROM {TABLE}")).scalar_one()

    found = store.get(grants[777].digest, datetime.now(UTC))
    assert count == 1000
    assert found is not None and found.account_id == grants[777].account_id


def test_the_proof_itself_is_never_stored(engine, store) -> None:
    proof = "the-secret-proof-value-1234567890"
    grant = _grant(10, digest=session_digest(proof))
    store.put(grant)

    with engine.connect() as connection:
        rows = connection.execute(sa.text(f"SELECT * FROM {TABLE}")).mappings().all()

    assert len(rows) == 1
    stored = rows[0]
    assert stored["digest"] == session_digest(proof)
    for column, value in stored.items():
        assert proof not in str(value), f"proof leaked into column {column}"
    assert proof not in str(dict(stored))
