"""Disposable real PostgreSQL databases for hosted Windows and Docker tests."""
import os
import uuid
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def _fresh_database(url, prefix):
    """Yield an object whose ``get_connection_url()`` names a fresh database.

    The database is created on the server at ``url`` and dropped afterwards.
    """
    name = prefix + uuid.uuid4().hex
    admin = create_engine(url, isolation_level="AUTOCOMMIT")

    class FreshDatabase:
        def get_connection_url(self):
            return url.set(database=name).render_as_string(hide_password=False)

    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        yield FreshDatabase()
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@contextmanager
def postgres_fixture(image):
    local = os.environ.get("TOWNLIGHT_CORE_TEST_LOCAL_PG_URL")
    if local:
        yield from _fresh_database(make_url(local), "townlight_core_local_")
        return
    native = os.environ.get("TOWNLIGHT_CORE_TEST_DATABASE_URL")
    if not native:
        from testcontainers.postgres import PostgresContainer
        with PostgresContainer(image) as database:
            yield database
        return
    url = make_url(native)
    assert url.host in {"127.0.0.1", "localhost"}
    assert url.port == 55439 and url.database == "postgres"
    name = "townlight_core_ci_" + uuid.uuid4().hex
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    class NativeDatabase:
        def get_connection_url(self):
            return url.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        yield NativeDatabase()
    finally:
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
