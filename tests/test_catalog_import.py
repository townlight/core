"""Tests for ``townlight_core.catalog.import_catalog``.

The unit tests use a fake async session that returns stored rows in database
collation order. The round-trip test needs a disposable real PostgreSQL with a
linguistic collation (testcontainers Docker, the hosted CI database, or a local
server named by ``TOWNLIGHT_CORE_TEST_LOCAL_PG_URL``) and skips without one.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._postgres_fixture import postgres_fixture
from townlight_core.catalog import CatalogInput, fingerprint, import_catalog, normalized_rows
from townlight_core.migrations.runner import upgrade_to_head

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

VERSION = "1.0.0"
ACTOR = "records-api"


def _bundle(version: str = VERSION, *, data_shape: str = "api") -> dict:
    return {
        "catalog_version": version,
        "domains": [
            {
                "domain": "synthetic-records",
                "systems": [
                    {
                        "vendor_name": "Cartegraph",
                        "access_protocol": "https",
                        "data_shape": data_shape,
                        "common_record_types": ["permits", "work_orders"],
                        "redaction_tier": 1,
                        "discovery_hints": {"ports": [443]},
                    },
                    {
                        "vendor_name": "CIS Infinity",
                        "access_protocol": "https",
                        "data_shape": data_shape,
                        "common_record_types": ["permits"],
                        "redaction_tier": 1,
                    },
                    {
                        "vendor_name": "acme",
                        "access_protocol": "https",
                        "data_shape": data_shape,
                        "common_record_types": ["licenses"],
                        "redaction_tier": 2,
                        "discovery_hints": {},
                    },
                    {
                        "vendor_name": "Beta",
                        "access_protocol": "https",
                        "data_shape": data_shape,
                        "common_record_types": ["licenses"],
                        "redaction_tier": 2,
                    },
                ],
            }
        ],
    }


def _rows(bundle: dict) -> list[dict]:
    return normalized_rows(CatalogInput.model_validate(bundle))


def _collated(rows: list[dict]) -> list[dict]:
    """Order rows the way a linguistic (en_US) collation orders them."""
    return sorted(
        rows,
        key=lambda r: (
            r["domain"].lower(),
            r["vendor_name"].lower(),
            r["access_protocol"].lower(),
        ),
    )


class _Result:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, *, prior: dict | None, existing: list[dict]) -> None:
        self.prior = prior
        self.existing = existing
        self.calls: list[tuple[str, dict | None]] = []
        self.inserts: list[tuple[str, dict]] = []

    async def execute(self, statement, parameters=None):
        sql = str(statement)
        self.calls.append((sql, parameters))
        if "pg_advisory_xact_lock" in sql:
            return _Result([])
        if "source_sha256" in sql:
            return _Result([dict(self.prior)] if self.prior else [])
        if "FROM system_catalog" in sql and sql.lstrip().startswith("SELECT"):
            return _Result([dict(row) for row in self.existing])
        self.inserts.append((sql, dict(parameters or {})))
        return _Result([])


async def test_exact_repeat_import_accepts_collation_ordered_stored_rows() -> None:
    bundle = _bundle()
    rows = _rows(bundle)
    # Python order differs from en_US collation order for both pairs.
    assert [r["vendor_name"] for r in rows] == ["Beta", "CIS Infinity", "Cartegraph", "acme"]
    stored = _collated(rows)
    assert [r["vendor_name"] for r in stored] == ["acme", "Beta", "Cartegraph", "CIS Infinity"]
    prior = {"source_sha256": fingerprint(rows)}
    session = _FakeSession(prior=prior, existing=stored)

    result = await import_catalog(session, bundle, actor_id=ACTOR)

    assert result == 0
    assert session.inserts == []
    assert len(session.calls) == 3


async def test_exact_adoption_without_prior_accepts_collation_ordered_rows() -> None:
    bundle = _bundle()
    rows = _rows(bundle)
    session = _FakeSession(prior=None, existing=_collated(rows))

    result = await import_catalog(session, bundle, actor_id=ACTOR)

    assert result == 0
    assert session.inserts == []


async def test_changed_catalog_with_existing_version_is_refused() -> None:
    original = _bundle()
    rows = _rows(original)
    session = _FakeSession(prior={"source_sha256": fingerprint(rows)}, existing=_collated(rows))

    with pytest.raises(ValueError, match="Catalog version differs or is incomplete"):
        await import_catalog(session, _bundle(data_shape="file-export"), actor_id=ACTOR)

    assert session.inserts == []


async def test_changed_catalog_without_prior_is_refused() -> None:
    original = _bundle()
    session = _FakeSession(prior=None, existing=_collated(_rows(original)))

    with pytest.raises(ValueError, match="Existing catalog version differs or is incomplete"):
        await import_catalog(session, _bundle(data_shape="file-export"), actor_id=ACTOR)

    assert session.inserts == []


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


@pytest.fixture(scope="function")
def pg_container():
    if not _postgres_available():
        pytest.skip(
            "Docker daemon or testcontainers[postgres] not available and neither "
            "TOWNLIGHT_CORE_TEST_DATABASE_URL nor TOWNLIGHT_CORE_TEST_LOCAL_PG_URL is set; "
            "PostgreSQL tests require a disposable container or one of those variables"
        )
    with postgres_fixture("pgvector/pgvector:pg17") as pg:
        yield pg


@contextlib.contextmanager
def _database_url_env(pg_container):
    old_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = pg_container.get_connection_url()
    try:
        yield
    finally:
        if old_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = old_url


def _async_url(sync_url: str) -> str:
    if "+psycopg2" in sync_url:
        return sync_url.replace("postgresql+psycopg2", "postgresql+asyncpg")
    if sync_url.startswith("postgresql://"):
        return sync_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return sync_url


async def test_real_postgres_repeat_import_after_restart(pg_container) -> None:
    with _database_url_env(pg_container):
        upgrade_to_head()

    engine = create_async_engine(_async_url(pg_container.get_connection_url()))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.connect() as connection:
            collation = (
                await connection.execute(
                    sa.text("SELECT datcollate FROM pg_database WHERE datname=current_database()")
                )
            ).scalar_one()
        if collation.lower() in {"c", "posix"}:
            pytest.skip(f"database collation {collation!r} is not linguistic")

        bundle = _bundle()
        rows = _rows(bundle)

        # First start: inserts the rows and records the Python-order fingerprint.
        async with factory() as session:
            inserted = await import_catalog(session, bundle, actor_id=ACTOR)
            await session.commit()
        assert inserted == len(rows)

        # Restart: a new session reads the stored rows back from PostgreSQL.
        async with factory() as session:
            repeated = await import_catalog(session, bundle, actor_id=ACTOR)
            await session.commit()
        assert repeated == 0

        # A genuinely changed catalog with the same version is still refused.
        async with factory() as session:
            with pytest.raises(ValueError, match="Catalog version differs"):
                await import_catalog(session, _bundle(data_shape="file-export"), actor_id=ACTOR)
            await session.rollback()
    finally:
        await engine.dispose()
