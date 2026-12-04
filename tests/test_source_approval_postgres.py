"""PostgreSQL-backed tests for the shared source, approval and link store.

These tests need a disposable real PostgreSQL (testcontainers Docker, the native
``TOWNLIGHT_CORE_TEST_DATABASE_URL`` used by hosted Windows CI, or
``TOWNLIGHT_CORE_TEST_LOCAL_PG_URL`` for a local server). Without any of those they skip;
the database-free self-approval proof lives in ``test_source_approval_self_approval.py``.
"""

from __future__ import annotations

import contextlib
import os

import pytest
import sqlalchemy as sa

from tests._postgres_fixture import postgres_fixture
from townlight_core.migrations.runner import upgrade_to_head
from townlight_core.source_approval import (
    Conflict,
    SelfApprovalProhibited,
    SourceApprovalRepository,
)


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


@pytest.fixture(scope="function")
def engine(pg_container):
    with _database_url_env(pg_container):
        upgrade_to_head()
    created = sa.create_engine(pg_container.get_connection_url(), future=True)
    try:
        yield created
    finally:
        created.dispose()


@pytest.fixture
def repository(engine):
    return SourceApprovalRepository(engine)


def _save(repository, scope_id="library", identifier="program-1", title="Story", author="author-1"):
    return repository.save_revision(
        scope_id,
        identifier,
        {"title": title, "body": "Body", "private_notes": "internal"},
        author_id=author,
        author_name="Author One",
        public={"title": title, "body": "Body"},
    )


def test_history_returns_revisions_in_order_and_current_is_latest(repository) -> None:
    first = _save(repository, title="First")
    second = _save(repository, title="Second")

    history = repository.history("library", "program-1")
    current = repository.current("library", "program-1")

    assert [row["revision"] for row in history] == [1, 2]
    assert [row["content"]["title"] for row in history] == ["First", "Second"]
    assert history[0]["sha256"] == first["sha256"]
    assert current["revision"] == 2
    assert current["sha256"] == second["sha256"]
    assert current["public"] == {"title": "Second", "body": "Body"}


def test_approve_binds_the_revision_hash(repository) -> None:
    saved = _save(repository)

    approval = repository.approve(
        "library",
        "program-1",
        saved["revision"],
        actor_id="approver-1",
        actor_name="Approver One",
        sha256=saved["sha256"],
    )

    assert approval["sha256"] == saved["sha256"]
    assert approval["actor_id"] == "approver-1"
    assert approval["self_approved"] is False
    assert repository.current("library", "program-1")["approval"]["actor_id"] == "approver-1"


def test_second_approval_of_one_revision_is_refused(repository) -> None:
    saved = _save(repository)
    repository.approve(
        "library",
        "program-1",
        saved["revision"],
        actor_id="approver-1",
        actor_name="Approver One",
    )

    with pytest.raises(Conflict, match="already approved"):
        repository.approve(
            "library",
            "program-1",
            saved["revision"],
            actor_id="approver-2",
            actor_name="Approver Two",
        )


def test_approval_with_a_stale_sha256_is_refused(repository) -> None:
    saved = _save(repository)

    with pytest.raises(Conflict, match="does not match"):
        repository.approve(
            "library",
            "program-1",
            saved["revision"],
            actor_id="approver-1",
            actor_name="Approver One",
            sha256="0" * 64,
        )


def test_self_approval_is_refused_by_default_and_allowed_when_configured(engine) -> None:
    saved = _save(SourceApprovalRepository(engine))

    with pytest.raises(SelfApprovalProhibited):
        SourceApprovalRepository(engine).approve(
            "library",
            "program-1",
            saved["revision"],
            actor_id="author-1",
            actor_name="Author One",
        )

    approving = SourceApprovalRepository(engine, self_approval_policy="allow")
    approval = approving.approve(
        "library",
        "program-1",
        saved["revision"],
        actor_id="author-1",
        actor_name="Author One",
    )
    assert approval["actor_id"] == "author-1"
    assert approval["self_approved"] is True
    with engine.connect() as connection:
        stored = connection.execute(
            sa.text(
                "SELECT self_approved FROM townlight_core_source_approvals "
                "WHERE scope_id = :scope_id AND identifier = :identifier "
                "AND revision = :revision"
            ),
            {
                "scope_id": "library",
                "identifier": "program-1",
                "revision": saved["revision"],
            },
        ).scalar_one()
    assert stored is True


def test_update_of_a_revision_row_is_refused_by_the_trigger(engine, repository) -> None:
    saved = _save(repository)

    with pytest.raises(sa.exc.DBAPIError, match="append-only"), engine.begin() as connection:
        connection.execute(
            sa.text(
                "UPDATE townlight_core_source_revisions SET author_name = 'Rewritten' "
                "WHERE scope_id = :scope_id AND identifier = :identifier "
                "AND revision = :revision"
            ),
            {
                "scope_id": "library",
                "identifier": "program-1",
                "revision": saved["revision"],
            },
        )

    assert repository.current("library", "program-1")["author_name"] == "Author One"


def test_delete_of_an_approval_is_refused_by_the_trigger(engine, repository) -> None:
    saved = _save(repository)
    repository.approve(
        "library",
        "program-1",
        saved["revision"],
        actor_id="approver-1",
        actor_name="Approver One",
    )

    with pytest.raises(sa.exc.DBAPIError, match="append-only"), engine.begin() as connection:
        connection.execute(
            sa.text(
                "DELETE FROM townlight_core_source_approvals "
                "WHERE scope_id = :scope_id AND identifier = :identifier "
                "AND revision = :revision"
            ),
            {
                "scope_id": "library",
                "identifier": "program-1",
                "revision": saved["revision"],
            },
        )


def test_two_scopes_with_the_same_identifier_do_not_mix(engine) -> None:
    library = SourceApprovalRepository(engine)
    elections = SourceApprovalRepository(engine)
    _save(library, scope_id="library", title="Library story")
    elections_saved = _save(elections, scope_id="elections", title="Election notice")

    library.approve(
        "library",
        "program-1",
        1,
        actor_id="approver-1",
        actor_name="Approver One",
    )

    assert [row["revision"] for row in library.history("library", "program-1")] == [1]
    assert [row["revision"] for row in elections.history("elections", "program-1")] == [1]
    assert library.current("library", "program-1")["content"]["title"] == "Library story"
    assert elections.current("elections", "program-1")["content"]["title"] == "Election notice"
    assert elections.current("elections", "program-1")["approval"] is None
    assert elections_saved["scope_id"] == "elections"


def test_link_records_a_publication_target_once(repository) -> None:
    saved = _save(repository)

    link = repository.link(
        "library",
        "program-1",
        saved["revision"],
        target_kind="article",
        target_id="article-9",
    )

    assert link["target_kind"] == "article"
    assert link["target_id"] == "article-9"
    with pytest.raises(Conflict, match="already linked"):
        repository.link(
            "library",
            "program-1",
            saved["revision"],
            target_kind="article",
            target_id="article-9",
        )
