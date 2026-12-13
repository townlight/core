"""PostgreSQL-backed tests for the durable handoff and receipt store.

These tests need a disposable real PostgreSQL, provided by the shared
``tests._postgres_fixture.postgres_fixture`` (a Docker container, the hosted CI database, or a
server named by ``TOWNLIGHT_CORE_TEST_LOCAL_PG_URL``). Without any of those the module skips
with a clear reason. The database-free contract proof lives in ``test_handoff_unit.py``.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import sqlalchemy as sa

from tests._postgres_fixture import postgres_fixture
from townlight_core.handoff import Conflict, HandoffStore, NotFound
from townlight_core.migrations.runner import upgrade_to_head


def _postgres_available() -> bool:
    if os.environ.get("TOWNLIGHT_CORE_TEST_DATABASE_URL") or os.environ.get(
        "TOWNLIGHT_CORE_TEST_LOCAL_PG_URL"
    ):
        return True
    try:
        import docker  # type: ignore[import-untyped]
        import testcontainers.postgres  # noqa: F401

        docker.from_env().ping()
        return True
    except Exception:  # noqa: BLE001 - any import/daemon failure means "not available"
        return False


@pytest.fixture(scope="session")
def pg_container():
    if not _postgres_available():
        pytest.skip(
            "Docker daemon or testcontainers[postgres] not available and neither "
            "TOWNLIGHT_CORE_TEST_DATABASE_URL nor TOWNLIGHT_CORE_TEST_LOCAL_PG_URL is set; "
            "PostgreSQL tests require a disposable container or one of those variables"
        )
    with postgres_fixture("pgvector/pgvector:pg17") as pg:
        yield pg

PENDING = {
    "source_id": "story-1",
    "source_revision": 4,
    "approval_ref": "approval-9",
    "correlation_id": "corr-9",
    "idempotency_key": "send-once",
    "payload": {"title": "Road work", "body": "Crews start Monday"},
}


@pytest.fixture(scope="session")
def engine(pg_container):
    url = pg_container.get_connection_url()
    old_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        upgrade_to_head()
    finally:
        if old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old_url
    created = sa.create_engine(url, future=True)
    try:
        yield created
    finally:
        created.dispose()


@pytest.fixture
def store(engine):
    with engine.begin() as connection:
        connection.execute(
            sa.text("TRUNCATE townlight_core_handoff_receipts, townlight_core_handoffs")
        )
    return HandoffStore(engine)


def _count(engine, table: str) -> int:
    with engine.connect() as connection:
        return connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_enqueue_is_idempotent_for_the_same_key_and_payload(store, engine) -> None:
    first = store.enqueue("utilities", **PENDING)
    second = store.enqueue("utilities", **PENDING)

    assert first["handoff_id"] == second["handoff_id"]
    assert second["status"] == "pending"
    assert second["payload_sha256"] == first["payload_sha256"]
    assert _count(engine, "townlight_core_handoffs") == 1


def test_same_key_with_a_new_payload_conflicts(store, engine) -> None:
    store.enqueue("utilities", **PENDING)

    changed = dict(PENDING, payload={"title": "Road work", "body": "Crews start Tuesday"})
    with pytest.raises(Conflict, match="different payload"):
        store.enqueue("utilities", **changed)

    assert _count(engine, "townlight_core_handoffs") == 1


def test_delivered_receipt_is_returned_on_an_exact_retry(store, engine) -> None:
    handoff = store.enqueue("utilities", **PENDING)
    receipt = {"reply_id": "reply-1", "accepted": True}

    first = store.mark_delivered(handoff["handoff_id"], receipt)
    second = store.mark_delivered(handoff["handoff_id"], receipt)

    assert second == first
    assert store.get(handoff["handoff_id"])["status"] == "delivered"
    assert store.get(handoff["handoff_id"])["receipt"]["receipt"] == receipt
    assert _count(engine, "townlight_core_handoff_receipts") == 1


def test_a_different_receipt_for_one_handoff_conflicts(store) -> None:
    handoff = store.enqueue("utilities", **PENDING)
    store.mark_delivered(handoff["handoff_id"], {"reply_id": "reply-1"})

    with pytest.raises(Conflict, match="different delivery receipt"):
        store.mark_delivered(handoff["handoff_id"], {"reply_id": "reply-2"})


def test_receipts_are_append_only(engine, store) -> None:
    handoff = store.enqueue("utilities", **PENDING)
    store.mark_delivered(handoff["handoff_id"], {"reply_id": "reply-1"})

    with pytest.raises(sa.exc.DBAPIError, match="append-only"), engine.begin() as connection:
        connection.execute(
            sa.text("UPDATE townlight_core_handoff_receipts SET receipt_json = '{}'::jsonb")
        )

    with pytest.raises(sa.exc.DBAPIError, match="append-only"), engine.begin() as connection:
        connection.execute(sa.text("DELETE FROM townlight_core_handoff_receipts"))


def test_failed_handoff_can_be_retried_and_delivered(store) -> None:
    handoff = store.enqueue("utilities", **PENDING)

    assert store.mark_failed(handoff["handoff_id"])["status"] == "failed"
    assert store.pending("utilities") == []

    retried = store.enqueue("utilities", **PENDING)
    assert retried["handoff_id"] == handoff["handoff_id"]
    assert retried["status"] == "pending"
    assert [row["handoff_id"] for row in store.pending("utilities")] == [handoff["handoff_id"]]

    delivered = store.mark_delivered(handoff["handoff_id"], {"reply_id": "reply-1"})
    assert delivered["handoff_id"] == handoff["handoff_id"]


def test_pending_and_get_are_scoped(store) -> None:
    utilities = store.enqueue("utilities", **PENDING)
    library = store.enqueue("library", **PENDING)

    assert [row["handoff_id"] for row in store.pending("utilities")] == [utilities["handoff_id"]]
    assert [row["handoff_id"] for row in store.pending("library")] == [library["handoff_id"]]
    assert store.get(utilities["handoff_id"], scope_id="utilities")["scope_id"] == "utilities"
    with pytest.raises(NotFound):
        store.get(utilities["handoff_id"], scope_id="library")


def test_two_threads_enqueue_one_key_and_create_one_row(store, engine) -> None:
    barrier = threading.Barrier(2)

    def send():
        barrier.wait(timeout=10)
        return store.enqueue("utilities", **PENDING)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(send), pool.submit(send)]]

    assert results[0]["handoff_id"] == results[1]["handoff_id"]
    assert _count(engine, "townlight_core_handoffs") == 1
